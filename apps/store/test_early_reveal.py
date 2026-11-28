import uuid
from unittest.mock import Mock, patch

from apps.chat.media import ensure_media_access
from apps.chat.tests import members
from apps.matching.models import Match
from apps.matching.services import request_unmask
from apps.profiles.models import MediaAsset, PrivateIdentity
from apps.safety.services import block_profile
from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .early_reveal import offer, photo, reserve, set_privacy
from .models import (
    EarlyRevealOrder,
    Entitlement,
    FinancialTransaction,
    PaymentCallbackLog,
    Product,
    Purchase,
)
from .payment_inbox import receive_callback, reconcile_callback
from .providers import CheckoutInitiation, TransactionQuery
from .services import create_purchase, process_daraja_callback
from .tasks import initiate_early_payment


class Provider:
    def __init__(self):
        self.calls = []
        self.error = None

    def initiate_stk(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return CheckoutInitiation("checkout-" + kwargs["account_reference"], "merchant")

    def query_transaction(self, **kwargs):
        return TransactionQuery(completed=True, result_code=0, raw={})


@override_settings(
    EARLY_REVEAL_MPESA_ENABLED=True,
    REQUIRE_VERIFICATION_PRE_UNMASK=True,
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class EarlyRevealTests(TestCase):
    def setUp(self):
        cache.clear()
        self.me, self.other, self.stranger = members()
        self.me.verification_level = self.other.verification_level = "none"
        for profile in (self.me, self.other):
            profile.save(update_fields=["verification_level"])
        self.match = Match.objects.create(profile_a=self.me, profile_b=self.other)
        self.identity = PrivateIdentity.objects.create(
            user=self.other.user, real_avatar_key="approved/original.jpg"
        )
        MediaAsset.objects.create(
            user=self.other.user,
            kind="avatar",
            status="ready",
            content_type="image/jpeg",
            incoming_key="incoming/photo",
            original_key=self.identity.real_avatar_key,
        )
        self.product, _ = Product.objects.update_or_create(
            code="unmask-fast-track",
            defaults={
                "name": "Instant photo reveal",
                "price_kes": 200,
                "kind": "unmask_fast_track",
                "is_active": True,
            },
        )
        self.provider = Provider()
        self.store = Mock()
        self.store.presign_private.return_value = "https://private.test/signed"
        self.client = APIClient()
        self.client.force_authenticate(self.me.user)
        self.enterContext(patch("apps.store.tasks.initiate_early_reveal.delay"))
        self.enterContext(patch("apps.store.tasks.reconcile_payment_callback.delay"))
        self.enterContext(patch("apps.notifications.service.enqueue_user_event"))

    def allow(self):
        return set_privacy(
            self.other.user, value=True, version=settings.EARLY_REVEAL_CONSENT_VERSION
        )

    def order(self, key=None):
        return reserve(self.me.user, self.match.pk, "0712345678", key or str(uuid.uuid4()))

    def callback(self, order, **changes):
        order.purchase.refresh_from_db()
        values = {
            "Amount": 200,
            "PhoneNumber": 254712345678,
            "MpesaReceiptNumber": "R" + order.pk.hex[:12],
        }
        values.update(changes)
        return {
            "Body": {
                "stkCallback": {
                    "CheckoutRequestID": order.purchase.checkout_request_id,
                    "MerchantRequestID": "merchant",
                    "ResultCode": 0,
                    "ResultDesc": "OK",
                    "CallbackMetadata": {
                        "Item": [{"Name": key, "Value": value} for key, value in values.items()]
                    },
                }
            }
        }

    def paid(self):
        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        process_daraja_callback(payload=self.callback(order), provider=self.provider)
        order.refresh_from_db()
        return order

    def test_default_is_private_and_no_generic_entitlement_can_bypass_it(self):
        self.assertFalse(offer(self.me.user, self.match.pk)["available"])
        with self.assertRaisesMessage(ValueError, "early_reveal_unavailable"):
            self.order()
        with self.assertRaisesMessage(ValueError, "early_reveal_requires_profile"):
            create_purchase(
                user=self.me.user,
                product_code=self.product.code,
                phone="0712345678",
                idempotency_key=str(uuid.uuid4()),
                provider=self.provider,
            )
        self.assertFalse(Purchase.objects.exists())

    def test_paid_photo_is_instant_one_way_without_verification_or_identity_access(self):
        order = self.paid()
        self.assertEqual(order.status, "granted")
        result = photo(self.me.user, self.match.pk, self.store)
        self.assertEqual(set(result), {"profile_id", "real_avatar_url", "expires_in", "access"})
        self.store.presign_private.assert_called_once_with(
            self.identity.real_avatar_key, ttl_seconds=60
        )
        self.match.refresh_from_db()
        self.assertEqual(self.match.state, "masked")
        self.assertIsNone(self.match.a_unmask_consent_at)
        self.assertFalse(Entitlement.objects.exists())
        with self.assertRaisesMessage(ValueError, "verification_required_before_unmask"):
            request_unmask(self.me, self.match.pk)
        with self.assertRaisesMessage(ValueError, "photos_require_mutual_reveal"):
            ensure_media_access(self.me, self.match.pk, "image")
        self.assertEqual(
            self.client.get(f"/api/v1/matches/{self.match.pk}/revealed/").status_code, 403
        )
        with self.assertRaises(ValueError):
            photo(self.other.user, self.match.pk, self.store)

    def test_duplicate_callbacks_and_requests_never_charge_or_grant_twice(self):
        self.allow()
        key = str(uuid.uuid4())
        order = self.order(key)
        self.assertEqual(self.order(key).pk, order.pk)
        self.assertEqual(self.order().pk, order.pk)
        initiate_early_payment(order.pk, self.provider)
        initiate_early_payment(order.pk, self.provider)
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.provider.calls[0]["amount_kes"], 200)
        payload = self.callback(order)
        for _ in range(3):
            process_daraja_callback(payload=payload, provider=self.provider)
        self.assertEqual(FinancialTransaction.objects.count(), 1)
        self.assertEqual(EarlyRevealOrder.objects.filter(status="granted").count(), 1)
        self.assertEqual(Purchase.objects.get().phone_ciphertext, b"")
        with self.assertRaisesMessage(ValueError, "early_reveal_already_unlocked"):
            self.order()

    def test_idempotency_key_cannot_change_phone_or_target(self):
        self.allow()
        key = str(uuid.uuid4())
        self.order(key)
        with self.assertRaisesMessage(ValueError, "idempotency_key_conflict"):
            reserve(self.me.user, self.match.pk, "0712345679", key)
        with self.assertRaisesMessage(ValueError, "idempotency_key_conflict"):
            reserve(self.me.user, uuid.uuid4(), "0712345678", key)

    def test_timeout_never_automatically_reissues_an_ambiguous_stk(self):
        self.allow()
        order = self.order()
        self.provider.error = TimeoutError()
        initiate_early_payment(order.pk, self.provider)
        initiate_early_payment(order.pk, self.provider)
        order.refresh_from_db()
        self.assertEqual(order.status, "payment_unknown")
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.order().pk, order.pk)

    def test_revocation_between_payment_and_confirmation_creates_refund_review(self):
        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        set_privacy(self.other.user, value=False, version=settings.EARLY_REVEAL_CONSENT_VERSION)
        process_daraja_callback(payload=self.callback(order), provider=self.provider)
        order.refresh_from_db()
        order.purchase.refresh_from_db()
        self.assertEqual(order.status, "refund_review")
        self.assertEqual(order.purchase.status, "completed")
        self.assertEqual(FinancialTransaction.objects.count(), 1)
        with self.assertRaises(ValueError):
            photo(self.me.user, self.match.pk, self.store)

    def test_photo_change_between_payment_and_confirmation_never_reveals_new_photo(self):
        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        self.identity.real_avatar_key = "replacement/photo.jpg"
        self.identity.save()
        MediaAsset.objects.create(
            user=self.other.user,
            kind="avatar",
            status="ready",
            content_type="image/jpeg",
            incoming_key="incoming/replacement",
            original_key=self.identity.real_avatar_key,
        )
        process_daraja_callback(payload=self.callback(order), provider=self.provider)
        order.refresh_from_db()
        self.assertEqual(order.status, "refund_review")

    def test_reenabling_owner_consent_does_not_revive_old_access(self):
        self.paid()
        set_privacy(self.other.user, value=False, version=settings.EARLY_REVEAL_CONSENT_VERSION)
        with self.assertRaises(ValueError):
            photo(self.me.user, self.match.pk, self.store)
        self.allow()
        with self.assertRaisesMessage(ValueError, "early_reveal_not_purchased"):
            photo(self.me.user, self.match.pk, self.store)

    def test_block_unmatch_and_cross_account_access_are_denied(self):
        order = self.paid()
        self.client.force_authenticate(self.stranger.user)
        self.assertEqual(
            self.client.get(f"/api/v1/early-reveal/orders/{order.pk}/").status_code, 404
        )
        with self.assertRaises(ValueError):
            photo(self.stranger.user, self.match.pk, self.store)
        block_profile(blocker=self.other, blocked=self.me)
        with self.assertRaises(ValueError):
            photo(self.me.user, self.match.pk, self.store)

    def test_owner_deletion_during_payment_preserves_money_record_without_access(self):
        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        self.other.user.delete()
        process_daraja_callback(payload=self.callback(order), provider=self.provider)
        order.refresh_from_db()
        self.assertEqual(order.status, "refund_review")
        self.assertEqual(FinancialTransaction.objects.count(), 1)

    def test_buyer_deletion_during_payment_cannot_grant_but_records_confirmed_funds(self):
        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        self.me.user.delete()
        process_daraja_callback(payload=self.callback(order), provider=self.provider)
        order.refresh_from_db()
        self.assertEqual(order.status, "refund_review")
        self.assertEqual(FinancialTransaction.objects.count(), 1)

    def test_fractional_amount_mismatch_never_unlocks(self):
        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        process_daraja_callback(payload=self.callback(order, Amount=200.99), provider=self.provider)
        order.refresh_from_db()
        self.assertNotEqual(order.status, "granted")
        self.assertFalse(FinancialTransaction.objects.exists())

    def test_failed_payment_and_pending_provider_confirmation_never_unlock(self):
        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        payload = self.callback(order)
        payload["Body"]["stkCallback"]["ResultCode"] = 1032
        row = receive_callback(payload)
        reconcile_callback(row.pk, self.provider)
        order.refresh_from_db()
        self.assertEqual(order.status, "failed")
        self.assertFalse(FinancialTransaction.objects.exists())

    def test_callback_before_checkout_linking_is_durable_and_recovers(self):
        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        payload = self.callback(order)
        checkout = order.purchase.checkout_request_id
        Purchase.objects.filter(pk=order.purchase_id).update(checkout_request_id=None)
        row = receive_callback(payload)
        self.assertNotIn("254712345678", str(row.payload))
        reconcile_callback(row.pk, self.provider)
        row.refresh_from_db()
        self.assertIsNone(row.processed_at)
        Purchase.objects.filter(pk=order.purchase_id).update(checkout_request_id=checkout)
        PaymentCallbackLog.objects.filter(pk=row.pk).update(next_attempt_at=timezone.now())
        reconcile_callback(row.pk, self.provider)
        row.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(order.status, "granted")
        self.assertIsNotNone(row.processed_at)
        self.assertEqual(row.payload_ciphertext, b"")

    @override_settings(EARLY_REVEAL_MPESA_ENABLED=False)
    def test_feature_switch_fails_closed(self):
        self.allow()
        with self.assertRaisesMessage(ValueError, "early_reveal_disabled"):
            self.order()

    def test_wrong_notice_version_is_rejected_and_no_price_is_taken_from_client(self):
        with self.assertRaisesMessage(ValueError, "early_reveal_notice_changed"):
            set_privacy(self.other.user, value=True, version="old")
        self.allow()
        response = self.client.post(
            f"/api/v1/matches/{self.match.pk}/early-reveal/checkout/",
            {"phone": "0712345678", "amount_kes": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["amount_kes"], 200)

    def test_invalid_nested_callback_is_rejected_without_crashing(self):
        for payload in [
            {"Body": "bad"},
            {"Body": {"stkCallback": []}},
            {
                "Body": {
                    "stkCallback": {
                        "CheckoutRequestID": "x",
                        "ResultCode": 0,
                        "CallbackMetadata": [],
                    }
                }
            },
        ]:
            with self.assertRaises(ValueError):
                receive_callback(payload)

    def test_underage_paused_and_unapproved_photos_cannot_be_purchased(self):
        self.allow()
        self.other.age_years = 17
        self.other.save(update_fields=["age_years"])
        with self.assertRaises(ValueError):
            self.order()
        self.other.age_years = 27
        self.other.is_discoverable = False
        self.other.save()
        with self.assertRaises(ValueError):
            self.order()
        self.other.is_discoverable = True
        self.other.save()
        MediaAsset.objects.filter(user=self.other.user).update(status="rejected")
        with self.assertRaises(ValueError):
            self.order()
        self.assertEqual(len(self.provider.calls), 0)

    def test_old_unscoped_entitlements_never_unlock_a_photo(self):
        self.allow()
        purchase = Purchase.objects.create(
            user=self.me.user,
            product=self.product,
            amount_kes=50,
            phone_hash="legacy",
            idempotency_key="legacy",
            status="completed",
        )
        Entitlement.objects.create(
            user=self.me.user, source_purchase=purchase, kind="unmask_fast_track", quantity=1
        )
        with self.assertRaisesMessage(ValueError, "early_reveal_not_purchased"):
            photo(self.me.user, self.match.pk, self.store)

    def test_reused_receipt_creates_review_instead_of_a_second_unlock(self):
        first = self.paid()
        set_privacy(self.other.user, value=False, version=settings.EARLY_REVEAL_CONSENT_VERSION)
        self.allow()
        cache.clear()
        second = self.order()
        initiate_early_payment(second.pk, self.provider)
        first.purchase.refresh_from_db()
        row = receive_callback(
            self.callback(second, MpesaReceiptNumber=first.purchase.mpesa_receipt)
        )
        reconcile_callback(row.pk, self.provider)
        second.refresh_from_db()
        self.assertEqual(second.status, "refund_review")
        self.assertEqual(FinancialTransaction.objects.count(), 1)

    def test_late_confirmed_payment_is_processed_after_expiry(self):
        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        Purchase.objects.filter(pk=order.purchase_id).update(status="expired")
        EarlyRevealOrder.objects.filter(pk=order.pk).update(status="expired")
        process_daraja_callback(payload=self.callback(order), provider=self.provider)
        order.refresh_from_db()
        self.assertEqual(order.status, "granted")

    def test_phone_limit_covers_separate_accounts(self):
        self.allow()
        with patch("apps.store.early_reveal.cache.add", return_value=False):
            with self.assertRaisesMessage(ValueError, "payment_cooldown"):
                self.order()
        self.assertFalse(Purchase.objects.exists())

    def test_cache_outage_cannot_initiate_a_payment(self):
        self.allow()
        with patch("apps.store.early_reveal.cache.add", side_effect=OSError("offline")):
            with self.assertRaisesMessage(ValueError, "payments_temporarily_unavailable"):
                self.order()
        self.assertFalse(Purchase.objects.exists())

    def test_normal_reveal_completing_while_payment_is_pending_does_not_double_sell(self):
        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        Match.objects.filter(pk=self.match.pk).update(state="unmasked")
        process_daraja_callback(payload=self.callback(order), provider=self.provider)
        order.refresh_from_db()
        self.assertEqual(order.status, "refund_review")

    def test_lost_receipt_callback_does_not_enable_another_charge_or_a_photo(self):
        from .tasks import query_early_payment

        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        query_early_payment(order.pk, self.provider)
        order.refresh_from_db()
        self.assertEqual(order.status, "payment_unknown")
        self.assertEqual(order.failure_reason, "confirmed_payment_receipt_missing")
        self.assertEqual(self.order().pk, order.pk)
        with self.assertRaises(ValueError):
            photo(self.me.user, self.match.pk, self.store)
        process_daraja_callback(payload=self.callback(order), provider=self.provider)
        order.refresh_from_db()
        self.assertEqual(order.status, "granted")

    def test_provider_outage_does_not_expire_or_reissue_an_stk(self):
        from datetime import timedelta

        from .tasks import expire_stale_purchases, query_early_payment

        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        EarlyRevealOrder.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(hours=1)
        )
        Purchase.objects.filter(pk=order.purchase_id).update(
            created_at=timezone.now() - timedelta(hours=1)
        )
        broken = Mock()
        broken.query_transaction.side_effect = TimeoutError()
        query_early_payment(order.pk, broken)
        expire_stale_purchases.run()
        order.refresh_from_db()
        order.purchase.refresh_from_db()
        self.assertEqual(order.purchase.status, "pending")
        self.assertEqual(self.order().pk, order.pk)
        self.assertEqual(len(self.provider.calls), 1)

    def test_query_does_not_overwrite_a_callback_that_completed_during_the_request(self):
        from .tasks import query_early_payment

        self.allow()
        order = self.order()
        initiate_early_payment(order.pk, self.provider)
        provider = Mock()

        def query(**kwargs):
            process_daraja_callback(payload=self.callback(order), provider=self.provider)
            return TransactionQuery(completed=False, result_code=1032, raw={})

        provider.query_transaction.side_effect = query
        query_early_payment(order.pk, provider)
        order.refresh_from_db()
        order.purchase.refresh_from_db()
        self.assertEqual(order.status, "granted")
        self.assertEqual(order.purchase.status, "completed")

    def test_admin_cannot_grant_access_or_record_a_refund_without_reference(self):
        from django.contrib.admin import AdminSite
        from django.core.exceptions import PermissionDenied, ValidationError

        from .admin import EarlyRevealOrderAdmin

        self.allow()
        order = self.order()
        admin = EarlyRevealOrderAdmin(EarlyRevealOrder, AdminSite())
        order.status = "granted"
        with self.assertRaises(PermissionDenied):
            admin.save_model(Mock(), order, Mock(), True)
        order.refresh_from_db()
        self.assertEqual(order.status, "reserved")
        order = self.paid()
        order.status = "refunded"
        with self.assertRaises(ValidationError):
            admin.save_model(Mock(), order, Mock(), True)
        order.refresh_from_db()
        self.assertEqual(order.status, "granted")

    def test_admin_can_release_an_unknown_payment_only_with_a_no_debit_reference(self):
        from django.contrib.admin import AdminSite
        from django.core.exceptions import ValidationError

        from .admin import EarlyRevealOrderAdmin

        self.allow()
        order = self.order()
        self.provider.error = TimeoutError()
        initiate_early_payment(order.pk, self.provider)
        order.refresh_from_db()
        admin = EarlyRevealOrderAdmin(EarlyRevealOrder, AdminSite())
        order.status = "failed"
        with self.assertRaises(ValidationError):
            admin.save_model(Mock(), order, Mock(), True)
        order.refund_reference = "MERCHANT-NO-DEBIT-CASE-123"
        admin.save_model(Mock(), order, Mock(), True)
        order.refresh_from_db()
        order.purchase.refresh_from_db()
        self.assertEqual(order.status, "failed")
        self.assertEqual(order.purchase.status, "failed")
        self.assertEqual(order.failure_reason, "merchant_confirmed_no_payment")

    def test_inactive_legacy_sku_still_allows_only_the_enabled_scoped_checkout(self):
        self.allow()
        Product.objects.filter(pk=self.product.pk).update(is_active=False)
        order = self.order()
        self.assertEqual(order.purchase.amount_kes, 200)
        with self.assertRaisesMessage(ValueError, "product_not_found"):
            create_purchase(
                user=self.me.user,
                product_code=self.product.code,
                phone="0712345678",
                idempotency_key=str(uuid.uuid4()),
                provider=self.provider,
            )


@override_settings(
    EARLY_REVEAL_MPESA_ENABLED=True,
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class EarlyRevealConcurrencyTests(TransactionTestCase):
    setUp = EarlyRevealTests.setUp
    allow = EarlyRevealTests.allow
    order = EarlyRevealTests.order

    def test_simultaneous_checkouts_and_workers_initiate_only_one_payment(self):
        from concurrent.futures import ThreadPoolExecutor

        from apps.accounts.models import User
        from django.db import close_old_connections, connections

        self.allow()

        def checkout(_):
            close_old_connections()
            try:
                return reserve(
                    User.objects.get(pk=self.me.user_id),
                    self.match.pk,
                    "0712345678",
                    str(uuid.uuid4()),
                ).pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(checkout, range(2)))
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(Purchase.objects.count(), 1)

        def initiate(_):
            close_old_connections()
            try:
                initiate_early_payment(ids[0], self.provider)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(initiate, range(2)))
        self.assertEqual(len(self.provider.calls), 1)
