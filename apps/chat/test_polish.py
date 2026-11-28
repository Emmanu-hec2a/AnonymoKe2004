import uuid
from unittest.mock import patch

from apps.matching.models import Match
from apps.safety.models import Block
from django.core.cache import cache
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from .activity import peer_activity, update_app_presence
from .media import attachment_data, purge_unused_chat_uploads
from .models import ChatAttachment, Message
from .services import delete_message, send_message
from .tests import members


@override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})
class ChatPolishTests(TestCase):
    def setUp(self):
        cache.clear()
        self.me, self.other, self.outsider = members()
        self.match = Match.objects.create(profile_a=self.me, profile_b=self.other)
        self.client = APIClient()
        self.client.force_authenticate(self.me.user)
        self.base = f"/api/v1/matches/{self.match.pk}/messages/"
        self.enterContext(patch("apps.safety.tasks.scan_content.delay"))
        self.enterContext(patch("apps.notifications.service.enqueue_user_event"))

    def own_message(self, **kwargs):
        return Message.objects.create(
            match=self.match,
            sender=self.me,
            body="A private hello",
            moderation_status="clear",
            **kwargs,
        )

    def test_only_sender_can_delete_and_retries_return_a_safe_tombstone(self):
        message = self.own_message()
        self.client.force_authenticate(self.other.user)
        self.assertEqual(self.client.delete(self.base + f"{message.pk}/").status_code, 404)
        message.refresh_from_db()
        self.assertIsNone(message.deleted_at)
        self.client.force_authenticate(self.me.user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(self.base + f"{message.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["body"], "Message deleted")
        self.assertIsNotNone(response.json()["deleted_at"])
        deleted_at = response.json()["deleted_at"]
        self.assertEqual(
            self.client.delete(self.base + f"{message.pk}/").json()["deleted_at"], deleted_at
        )
        message.refresh_from_db()
        self.assertEqual(message.body, "")
        self.client.force_authenticate(self.other.user)
        timeline = self.client.get(self.base + "?paged=1").json()["items"]
        self.assertEqual(timeline[0]["body"], "Message deleted")

    def test_blocked_or_foreign_participants_cannot_delete(self):
        message = self.own_message()
        with self.assertRaises(ValueError):
            delete_message(self.outsider, self.match.pk, message.pk)
        Block.objects.create(blocker=self.other, blocked=self.me)
        with self.assertRaises(ValueError):
            delete_message(self.me, self.match.pk, message.pk)

    def test_deleted_replies_and_attachments_never_expose_originals(self):
        asset = ChatAttachment.objects.create(
            match=self.match,
            sender=self.me,
            kind="audio",
            status="ready",
            content_type="audio/mp4",
            size_bytes=100,
            incoming_key="chat/incoming/delete",
            object_key="chat/processed/delete",
        )
        original = self.own_message(attachment=asset)
        reply = send_message(self.other, self.match.pk, "Reply", uuid.uuid4(), original.pk).message
        delete_message(self.me, self.match.pk, original.pk)
        for viewer in (self.me, self.other):
            with self.assertRaisesMessage(ValueError, "attachment_not_found"):
                attachment_data(asset, viewer)
        rows = self.client.get(self.base + "?paged=1").json()["items"]
        removed = next(row for row in rows if row["message_id"] == str(original.pk))
        self.assertIsNone(removed["attachment"])
        # Recipient's queued reply is invisible to this viewer until moderation.
        from .serializers import MessageSerializer

        reply.refresh_from_db()
        rendered = MessageSerializer(reply, context={"viewer": self.other}).data
        self.assertEqual(rendered["reply_to"]["body"], "Message unavailable")
        self.assertFalse(rendered["reply_to"]["available"])
        with patch("apps.compliance.services.default_object_storage") as storage:
            purge_unused_chat_uploads.run()
            storage.return_value.delete_keys.assert_called_once()
        self.assertFalse(ChatAttachment.objects.filter(pk=asset.pk).exists())

    def test_voice_only_post_accepts_empty_and_omitted_caption(self):
        for caption in ({}, {"body": ""}):
            asset = ChatAttachment.objects.create(
                match=self.match,
                sender=self.me,
                kind="audio",
                status="ready",
                content_type="audio/mp4",
                size_bytes=100,
                incoming_key=f"chat/{uuid.uuid4()}",
            )
            response = self.client.post(
                self.base,
                {
                    **caption,
                    "attachment_id": str(asset.pk),
                    "client_message_id": str(uuid.uuid4()),
                },
                format="json",
            )
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(response.json()["body"], "")
        self.assertEqual(self.client.post(self.base, {"body": ""}, format="json").status_code, 400)

    def test_foreground_app_presence_is_visible_to_matches_without_opening_chat(self):
        session = str(uuid.uuid4())
        response = self.client.put(
            "/api/v1/me/presence/",
            {
                "session_id": session,
                "active": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(peer_activity(self.other, self.match.pk)["active"])
        self.assertFalse(peer_activity(self.other, self.match.pk)["typing"])
        with self.assertRaises(ValueError):
            peer_activity(self.outsider, self.match.pk)
        self.client.put(
            "/api/v1/me/presence/", {"session_id": session, "active": False}, format="json"
        )
        self.assertFalse(peer_activity(self.other, self.match.pk)["active"])

    def test_presence_multi_device_and_crash_expiry(self):
        with patch("apps.chat.activity.time.time", return_value=1000):
            update_app_presence(self.me, "one", active=True)
            update_app_presence(self.me, "two", active=True)
            update_app_presence(self.me, "one", active=False)
            self.assertTrue(peer_activity(self.other, self.match.pk)["active"])
        with patch("apps.chat.activity.time.time", return_value=1046):
            self.assertFalse(peer_activity(self.other, self.match.pk)["active"])

    def test_new_routes_reject_unsupported_methods(self):
        self.assertEqual(self.client.post("/api/v1/me/presence/", {}).status_code, 405)
        message = self.own_message()
        self.assertEqual(self.client.post(self.base + f"{message.pk}/", {}).status_code, 405)


@override_settings(CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})
class RealtimePolishTests(TransactionTestCase):
    def test_app_presence_deletion_and_reveal_updates_reach_a_chat_peer(self):
        from apps.accounts.authentication import AuthenticationService
        from apps.matching.services import request_unmask
        from asgiref.sync import async_to_sync
        from channels.db import database_sync_to_async
        from channels.testing import WebsocketCommunicator

        from config.asgi import application

        me, other, _ = members()
        match = Match.objects.create(profile_a=me, profile_b=other)
        message = Message.objects.create(
            match=match, sender=me, body="Remove this", moderation_status="clear"
        )
        token = AuthenticationService.issue_session(other.user).access_token

        async def scenario():
            connection = WebsocketCommunicator(
                application,
                f"/ws/v1/matches/{match.pk}/",
                headers=[(b"authorization", f"Bearer {token}".encode())],
            )
            self.assertTrue((await connection.connect())[0])

            async def until(predicate):
                for _ in range(8):
                    event = await connection.receive_json_from(timeout=2)
                    if predicate(event):
                        return event
                self.fail("Expected realtime event did not arrive")

            await database_sync_to_async(update_app_presence)(me, "app-only", active=True)
            await until(lambda event: event.get("active") is True)
            await database_sync_to_async(delete_message)(me, match.pk, message.pk)
            removed = await until(lambda event: event.get("type") == "message.deleted")
            self.assertEqual(removed["body"], "Message deleted")
            self.assertNotIn("Remove this", str(removed))
            await database_sync_to_async(request_unmask)(me, match.pk)
            await until(lambda event: event.get("type") == "match.changed")
            await connection.disconnect()

        with patch("apps.notifications.service.enqueue_user_event"):
            async_to_sync(scenario)()
