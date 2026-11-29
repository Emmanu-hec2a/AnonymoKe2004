import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from apps.discovery.services import candidate_queryset
from apps.safety.models import Block
from apps.store.models import Entitlement, Product, Purchase
from django.core import signing
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import tests as fixtures
from .models import Match, Swipe
from .services import (
    INCOMING_LIKE_SALT,
    expire_unanswered_likes,
    record_swipe,
    respond_to_incoming_like,
    undo_pass,
)


@override_settings(REQUIRE_VERIFICATION_PRE_DISCOVERY=False)
class IncomingLikesTests(TestCase):
    profile = fixtures.MatchesIntegrationTests.profile

    def setUp(self):
        cache.clear()
        self.me = self.profile("recipient")
        self.client = APIClient()
        self.client.force_authenticate(user=self.me.user)

    def incoming(self, name="liker", age=None):
        person = self.profile(name)
        swipe = Swipe.objects.create(
            from_profile=person, to_profile=self.me, action="like", client_swipe_id=uuid.uuid4()
        )
        if age:
            Swipe.objects.filter(pk=swipe.pk).update(created_at=timezone.now() - age)
            swipe.refresh_from_db()
        return person, swipe

    def queue(self, **query):
        response = self.client.get("/api/v1/likes/", query)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response["Cache-Control"], "no-store, private")
        return response.data

    def respond(self, card, action="like", nonce=None, **changes):
        payload = {
            "profile_id": card["profile_id"],
            "response_token": card["response_token"],
            "action": action,
            "client_swipe_id": str(nonce or uuid.uuid4()),
        }
        payload.update(changes)
        return self.client.post("/api/v1/likes/respond/", payload, format="json")

    def premium(self):
        product = Product.objects.create(
            code="likes-test-premium", name="Weekly", kind="premium", price_kes=150
        )
        purchase = Purchase.objects.create(
            user=self.me.user,
            product=product,
            amount_kes=150,
            phone_hash="0" * 64,
            idempotency_key=str(uuid.uuid4()),
            status="completed",
        )
        return Entitlement.objects.create(
            user=self.me.user,
            kind="premium",
            quantity=1,
            source_purchase=purchase,
            expires_at=timezone.now() + timedelta(days=7),
        )

    def test_free_queue_is_single_oldest_and_cannot_be_paginated(self):
        first, _ = self.incoming("oldest", timedelta(days=6))
        self.incoming("newest")
        page = self.queue()
        self.assertTrue(page["can_view"])
        self.assertFalse(page["can_view_all"])
        self.assertEqual(page["view_mode"], "single")
        self.assertEqual(page["ttl_days"], 7)
        self.assertEqual(page["count"], 2)
        self.assertIsNone(page["next_cursor"])
        self.assertEqual([x["profile_id"] for x in page["items"]], [str(first.public_id)])
        self.assertEqual(
            self.queue(cursor="untrusted")["items"][0]["profile_id"], str(first.public_id)
        )
        for key in ("real_avatar_url", "email", "gender", "social_handles"):
            self.assertNotIn(key, page["items"][0])

    def test_free_pass_advances_and_like_back_matches_without_premium(self):
        first, _ = self.incoming("first", timedelta(hours=1))
        second, _ = self.incoming("second")
        response = self.respond(self.queue()["items"][0], "pass")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["is_match"])
        self.assertEqual(Swipe.objects.get(from_profile=self.me, to_profile=first).action, "pass")
        page = self.queue()
        self.assertEqual(page["count"], 1)
        self.assertEqual(page["items"][0]["profile_id"], str(second.public_id))
        response = self.respond(page["items"][0])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["is_match"])
        self.assertEqual(Match.objects.get().state, "masked")
        self.assertEqual(self.queue()["count"], 0)

    def test_premium_pagination_then_expiry_discards_cursor(self):
        for i in range(22):
            self.incoming(f"person{i}", timedelta(minutes=22 - i))
        entitlement = self.premium()
        page = self.queue()
        self.assertTrue(page["can_view_all"])
        self.assertEqual(len(page["items"]), 20)
        more = self.queue(cursor=page["next_cursor"])
        self.assertEqual(len(more["items"]), 2)
        self.assertFalse(
            set(x["profile_id"] for x in page["items"])
            & set(x["profile_id"] for x in more["items"])
        )
        Entitlement.objects.filter(pk=entitlement.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        downgraded = self.queue(cursor=page["next_cursor"])
        self.assertFalse(downgraded["can_view_all"])
        self.assertEqual(len(downgraded["items"]), 1)
        self.assertIsNone(downgraded["next_cursor"])

    def test_retry_is_idempotent_after_match_and_conflicting_action_is_rejected(self):
        self.incoming()
        card = self.queue()["items"][0]
        nonce = uuid.uuid4()
        first = self.respond(card, nonce=nonce)
        second = self.respond(card, nonce=nonce)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(second.data, first.data)
        self.assertEqual(Match.objects.count(), 1)
        self.assertEqual(Swipe.objects.filter(from_profile=self.me).count(), 1)
        self.assertEqual(
            self.respond(card, "pass", nonce=nonce).data["error"]["code"],
            "client_swipe_id_conflict",
        )

    def test_withdrawn_and_replaced_likes_never_create_outgoing_like(self):
        person, swipe = self.incoming()
        card = self.queue()["items"][0]
        undo_pass(person, swipe.client_swipe_id)
        self.assertEqual(self.respond(card).data["error"]["code"], "incoming_like_unavailable")
        record_swipe(person, self.me.public_id, "like", uuid.uuid4())
        self.assertEqual(self.respond(card).data["error"]["code"], "incoming_like_unavailable")
        self.assertFalse(Swipe.objects.filter(from_profile=self.me).exists())
        self.assertEqual(self.respond(self.queue()["items"][0]).status_code, 200)

    def test_signed_offer_is_bound_to_recipient_target_and_expiry(self):
        self.incoming()
        card = self.queue()["items"][0]
        token = card["response_token"]
        bad = self.respond(card, response_token=token + "tampered")
        self.assertEqual(bad.data["error"]["code"], "like_response_invalid")
        stranger = self.profile("stranger")
        self.assertEqual(
            self.respond(card, profile_id=str(stranger.public_id)).data["error"]["code"],
            "like_response_invalid",
        )
        self.client.force_authenticate(user=stranger.user)
        self.assertEqual(self.respond(card).data["error"]["code"], "like_response_invalid")
        self.client.force_authenticate(user=self.me.user)
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 901):
            self.assertEqual(self.respond(card).data["error"]["code"], "like_response_expired")
        self.assertFalse(Swipe.objects.filter(from_profile=self.me).exists())
        self.assertEqual(
            signing.loads(token, salt=INCOMING_LIKE_SALT)["recipient"], str(self.me.public_id)
        )

    def test_expiry_is_enforced_before_cleanup_and_does_not_resurrect_undone(self):
        person, old = self.incoming("expired", timedelta(days=7, seconds=1))
        _, active = self.incoming("active", timedelta(days=6, hours=23))
        _, undone = self.incoming("undone", timedelta(days=2))
        Swipe.objects.filter(pk=undone.pk).update(is_undone=True)
        self.assertEqual(self.queue()["count"], 1)
        self.assertFalse(candidate_queryset(self.me).get(pk=person.pk).liked_me)
        sent = APIClient()
        sent.force_authenticate(user=person.user)
        self.assertEqual(sent.get("/api/v1/likes/sent/").data["count"], 0)
        self.assertFalse(record_swipe(self.me, person.public_id, "like", uuid.uuid4()).match)
        self.assertEqual(expire_unanswered_likes(), 1)
        active.refresh_from_db()
        undone.refresh_from_db()
        old.refresh_from_db()
        self.assertFalse(active.is_undone)
        self.assertTrue(undone.is_undone)
        self.assertTrue(old.is_undone)

    def test_expiry_after_card_loaded_rejects_response(self):
        _, swipe = self.incoming()
        card = self.queue()["items"][0]
        Swipe.objects.filter(pk=swipe.pk).update(created_at=timezone.now() - timedelta(days=8))
        self.assertEqual(self.respond(card).data["error"]["code"], "incoming_like_unavailable")
        self.assertFalse(Swipe.objects.filter(from_profile=self.me).exists())

    def test_block_paused_suspended_and_preferences_are_enforced(self):
        person, _ = self.incoming()
        card = self.queue()["items"][0]
        for changes in ({"is_discoverable": False}, {"min_age_pref": 35}):
            original = {key: getattr(person, key) for key in changes}
            for key, value in changes.items():
                setattr(person, key, value)
            person.save()
            self.assertEqual(self.queue()["count"], 0)
            self.assertEqual(self.respond(card).status_code, 400)
            for key, value in original.items():
                setattr(person, key, value)
            person.save()
        person.user.status = "suspended"
        person.user.save()
        self.assertEqual(self.queue()["count"], 0)
        self.assertEqual(self.respond(card).status_code, 400)
        person.user.status = "active"
        person.user.save()
        Block.objects.create(blocker=person, blocked=self.me)
        self.assertEqual(self.queue()["count"], 0)
        self.assertEqual(self.respond(card).status_code, 400)
        self.assertFalse(Swipe.objects.filter(from_profile=self.me).exists())

    def test_anonymous_and_invalid_payloads_are_rejected(self):
        self.assertEqual(self.client.post("/api/v1/likes/respond/", {}).status_code, 400)
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get("/api/v1/likes/").status_code, 401)
        self.assertEqual(self.client.post("/api/v1/likes/respond/", {}).status_code, 401)


@override_settings(REQUIRE_VERIFICATION_PRE_DISCOVERY=False)
class IncomingLikesConcurrencyTests(TransactionTestCase):
    profile = fixtures.MatchesIntegrationTests.profile

    def test_withdrawal_race_never_leaves_an_unintended_outgoing_like(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL advisory locking required")
        me = self.profile("racing-recipient")
        other = self.profile("racing-liker")
        swipe = Swipe.objects.create(
            from_profile=other, to_profile=me, action="like", client_swipe_id=uuid.uuid4()
        )
        token = signing.dumps(
            {
                "recipient": str(me.public_id),
                "liker": str(other.public_id),
                "nonce": str(swipe.client_swipe_id),
            },
            salt=INCOMING_LIKE_SALT,
        )
        barrier = Barrier(2)

        def run(action):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                try:
                    if action == "respond":
                        respond_to_incoming_like(me, other.public_id, "like", uuid.uuid4(), token)
                    else:
                        undo_pass(other, swipe.client_swipe_id)
                    return "ok"
                except ValueError as exc:
                    return str(exc)
            finally:
                close_old_connections()

        with (
            patch("apps.matching.services._queue_event"),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [pool.submit(run, action) for action in ("respond", "withdraw")]
            response, withdrawal = [future.result(timeout=20) for future in futures]
        if response == "ok":
            self.assertEqual(withdrawal, "like_already_matched")
            self.assertEqual(Match.objects.count(), 1)
        else:
            self.assertEqual(response, "incoming_like_unavailable")
            self.assertEqual(withdrawal, "ok")
            self.assertFalse(Match.objects.exists())
            self.assertFalse(Swipe.objects.filter(from_profile=me).exists())

    def test_concurrent_duplicate_response_creates_one_match(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL advisory locking required")
        me, other = self.profile("concurrent-recipient"), self.profile("concurrent-liker")
        swipe = Swipe.objects.create(
            from_profile=other, to_profile=me, action="like", client_swipe_id=uuid.uuid4()
        )
        token = signing.dumps(
            {
                "recipient": str(me.public_id),
                "liker": str(other.public_id),
                "nonce": str(swipe.client_swipe_id),
            },
            salt=INCOMING_LIKE_SALT,
        )
        nonce, barrier = uuid.uuid4(), Barrier(2)

        def respond():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return respond_to_incoming_like(me, other.public_id, "like", nonce, token).match.pk
            finally:
                close_old_connections()

        with (
            patch("apps.matching.services._queue_event"),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [pool.submit(respond) for _ in range(2)]
            matches = [future.result(timeout=20) for future in futures]
        self.assertEqual(matches[0], matches[1])
        self.assertEqual(Match.objects.count(), 1)
        self.assertEqual(Swipe.objects.filter(from_profile=me).count(), 1)
