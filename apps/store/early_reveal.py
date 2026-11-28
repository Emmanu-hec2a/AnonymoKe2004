import hashlib
import logging

from apps.accounts.models import User
from apps.compliance.consent import has_active_consent
from apps.compliance.models import ConsentRecord
from apps.core.crypto import encrypt_text
from apps.matching.models import Match
from apps.matching.services import participant_match
from apps.profiles.models import MediaAsset, PrivateIdentity, Profile
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from .models import EarlyRevealOrder, Product, Purchase
from .services import _phone_hash, normalize_kenyan_phone

logger = logging.getLogger("anonymoke.store")
CONSENT_TYPE = "early_photo_reveal"
NOTICE = (
    "Optional instant photo reveal: allow your existing matches to pay for one-way access "
    "to your current approved, unblurred profile photo without asking you each time or "
    "requiring verification. Your identity details and chat-photo permissions stay private. "
    "You can switch this off at any time. Replacing your photo also ends existing early "
    "access. Previously issued photo links can remain valid for up to 60 seconds. "
    "A viewer may save or photograph a photo they have already seen."
)
PENDING = ["reserved", "starting", "pending", "payment_unknown"]


def enabled():
    return settings.EARLY_REVEAL_MPESA_ENABLED


def owner_consent(user):
    record = (
        ConsentRecord.objects.filter(user=user, consent_type=CONSENT_TYPE)
        .order_by("-granted_at", "-pk")
        .first()
    )
    return (
        record
        if (
            record
            and record.granted
            and not record.revoked_at
            and record.version == settings.EARLY_REVEAL_CONSENT_VERSION
        )
        else None
    )


def privacy_state(user):
    return {
        "enabled": bool(owner_consent(user)),
        "notice": NOTICE,
        "consent_version": settings.EARLY_REVEAL_CONSENT_VERSION,
    }


@transaction.atomic
def set_privacy(user, *, value, version):
    User.objects.select_for_update().get(pk=user.pk)
    if version != settings.EARLY_REVEAL_CONSENT_VERSION:
        raise ValueError("early_reveal_notice_changed")
    current = owner_consent(user)
    if bool(current) == value:
        return privacy_state(user)
    if value and not has_active_consent(user, "sensitive_data"):
        raise ValueError("sensitive_data_consent_required")
    ConsentRecord.objects.filter(
        user=user, consent_type=CONSENT_TYPE, revoked_at__isnull=True
    ).update(revoked_at=timezone.now())
    ConsentRecord.objects.create(
        user=user,
        consent_type=CONSENT_TYPE,
        version=version,
        granted=value,
        revoked_at=None if value else timezone.now(),
    )
    return privacy_state(user)


def _scope(viewer, match_id):
    if not enabled():
        raise ValueError("early_reveal_disabled")
    profile = Profile.objects.filter(user=viewer).first()
    if not profile or viewer.status != "active":
        raise ValueError("match_not_found")
    match = participant_match(profile, match_id)
    target = match.profile_b if match.profile_a_id == profile.pk else match.profile_a
    if not target.is_discoverable or target.age_years is None or target.age_years < 18:
        raise ValueError("early_reveal_unavailable")
    if profile.age_years is None or profile.age_years < 18:
        raise ValueError("early_reveal_unavailable")
    if not all(has_active_consent(p.user, "sensitive_data") for p in (profile, target)):
        raise ValueError("early_reveal_unavailable")
    consent = owner_consent(target.user)
    identity = PrivateIdentity.objects.filter(user=target.user).first()
    if not consent or not identity or not identity.real_avatar_key:
        raise ValueError("early_reveal_unavailable")
    if not MediaAsset.objects.filter(
        user=target.user, kind="avatar", status="ready", original_key=identity.real_avatar_key
    ).exists():
        raise ValueError("early_reveal_unavailable")
    digest = hashlib.sha256(identity.real_avatar_key.encode()).hexdigest()
    return match, target, consent, digest, identity.real_avatar_key


def order_data(order):
    return {
        "order_id": str(order.pk),
        "purchase_id": str(order.purchase_id),
        "status": (
            order.status
            if order.status in ["granted", "refund_review", "refunded"]
            else "expired"
            if order.purchase.status == "expired"
            else "failed"
            if order.purchase.status in ["failed", "cancelled"]
            else order.status
        ),
        "amount_kes": order.purchase.amount_kes,
        "payment_status": order.purchase.status,
        "refund_review": order.status == "refund_review",
    }


def offer(viewer, match_id):
    # Membership is checked even when the feature is disabled.
    profile = Profile.objects.filter(user=viewer).first()
    if not profile:
        raise ValueError("match_not_found")
    participant_match(profile, match_id)
    result = {"available": False, "unlocked": False, "amount_kes": 200, "order": None}
    pending = (
        EarlyRevealOrder.objects.filter(
            viewer=viewer, match_id=match_id, status__in=PENDING + ["refund_review"]
        )
        .exclude(status__in=PENDING, purchase__status__in=["failed", "cancelled", "expired"])
        .select_related("purchase")
        .order_by("-created_at")
        .first()
    )
    if pending:
        result["order"] = order_data(pending)
    try:
        match, _, consent, digest, _ = _scope(viewer, match_id)
    except ValueError:
        return result
    grant = (
        EarlyRevealOrder.objects.filter(
            viewer=viewer, match=match, owner_consent=consent, photo_digest=digest, status="granted"
        )
        .select_related("purchase")
        .first()
    )
    result["unlocked"] = bool(grant)
    result["available"] = not grant and not pending and match.state == "masked"
    if grant:
        result["order"] = order_data(grant)
    return result


@transaction.atomic
def reserve(viewer, match_id, phone, key):
    if not key or len(key) > 128:
        raise ValueError("idempotency_key_required")
    User.objects.select_for_update().get(pk=viewer.pk)
    normalized = normalize_kenyan_phone(phone)
    prior = (
        EarlyRevealOrder.objects.filter(viewer=viewer, purchase__idempotency_key=key)
        .select_related("purchase")
        .first()
    )
    if prior:
        if str(prior.match_id) != str(match_id) or prior.purchase.phone_hash != _phone_hash(
            normalized
        ):
            raise ValueError("idempotency_key_conflict")
        return prior
    if Purchase.objects.filter(user=viewer, idempotency_key=key).exists():
        raise ValueError("idempotency_key_conflict")
    match, target, consent, digest, _ = _scope(viewer, match_id)
    if match.state != "masked":
        raise ValueError("normal_reveal_already_available")
    if EarlyRevealOrder.objects.filter(
        viewer=viewer, match=match, owner_consent=consent, photo_digest=digest, status="granted"
    ).exists():
        raise ValueError("early_reveal_already_unlocked")
    EarlyRevealOrder.objects.filter(
        viewer=viewer, match=match, status__in=PENDING, purchase__status__in=["failed", "cancelled"]
    ).update(status="failed")
    EarlyRevealOrder.objects.filter(
        viewer=viewer, match=match, status__in=PENDING, purchase__status="expired"
    ).update(status="expired")
    pending = (
        EarlyRevealOrder.objects.filter(viewer=viewer, match=match, status__in=PENDING)
        .select_related("purchase")
        .first()
    )
    if pending:
        return pending
    product = Product.objects.filter(
        code="unmask-fast-track", kind="unmask_fast_track", price_kes=200
    ).first()
    if not product:
        raise ValueError("early_reveal_disabled")
    # A phone-wide limit also covers abuse through several email accounts.
    phone_key = _phone_hash(normalized)
    bucket = int(timezone.now().timestamp() // 3600)
    try:
        if not cache.add(f"early-payment-cooldown:{phone_key}", 1, timeout=60):
            raise ValueError("payment_cooldown")
        rate_key = f"early-payment-hour:{phone_key}:{bucket}"
        cache.add(rate_key, 0, timeout=3660)
        if cache.incr(rate_key) > 5:
            raise ValueError("payment_phone_limit")
    except ValueError:
        raise
    except Exception as error:  # noqa: BLE001 - fail closed when abuse limits are unavailable
        raise ValueError("payments_temporarily_unavailable") from error
    purchase = Purchase.objects.create(
        user=viewer,
        product=product,
        amount_kes=200,
        phone_hash=_phone_hash(normalized),
        phone_ciphertext=encrypt_text(normalized),
        idempotency_key=key,
    )
    order = EarlyRevealOrder.objects.create(
        purchase=purchase,
        viewer=viewer,
        match=match,
        target=target,
        owner_consent=consent,
        photo_digest=digest,
    )

    def dispatch():
        try:
            from .tasks import initiate_early_reveal

            initiate_early_reveal.delay(str(order.pk))
        except Exception:  # noqa: BLE001 - the durable order is recovered by beat
            logger.warning("early_reveal_initiation_pending")

    transaction.on_commit(dispatch)
    return order


def fulfill(purchase):
    order = EarlyRevealOrder.objects.select_for_update().filter(purchase=purchase).first()
    if not order:
        EarlyRevealOrder.objects.create(
            purchase=purchase,
            viewer=purchase.user,
            status="refund_review",
            failure_reason="legacy_unscoped_early_reveal",
        )
        return True
    if order.status in ["granted", "refunded", "refund_review"]:
        return True
    try:
        if (
            purchase.amount_kes != 200
            or purchase.product.code != "unmask-fast-track"
            or purchase.product.kind != "unmask_fast_track"
        ):
            raise ValueError("purchase_scope_mismatch")
        if not order.viewer_id or not order.match_id or purchase.user_id != order.viewer_id:
            raise ValueError("account_unavailable")
        Match.objects.select_for_update().get(pk=order.match_id)
        match, target, consent, digest, _ = _scope(order.viewer, order.match_id)
        if match.state != "masked":
            raise ValueError("normal_reveal_already_available")
        if (
            target.pk != order.target_id
            or consent.pk != order.owner_consent_id
            or digest != order.photo_digest
        ):
            raise ValueError("photo_visibility_changed")
        if (
            EarlyRevealOrder.objects.filter(
                viewer=order.viewer,
                match=match,
                owner_consent=consent,
                photo_digest=digest,
                status="granted",
            )
            .exclude(pk=order.pk)
            .exists()
        ):
            raise ValueError("duplicate_paid_unlock")
    except (ValueError, Match.DoesNotExist) as error:
        order.status = "refund_review"
        order.failure_reason = str(error)[:64]
    else:
        order.status = "granted"
        order.granted_at = timezone.now()
    order.save(update_fields=["status", "failure_reason", "granted_at", "updated_at"])

    def publish():
        try:
            from asgiref.sync import async_to_sync
            from channels.layers import get_channel_layer

            layer = get_channel_layer()
            if layer and order.match_id:
                async_to_sync(layer.group_send)(
                    f"match-{order.match_id}", {"type": "chat.match_changed"}
                )
        except Exception:  # noqa: BLE001
            logger.warning("early_reveal_realtime_unavailable")

    transaction.on_commit(publish)
    return True


@transaction.atomic
def photo(viewer, match_id, store=None):
    # Consent changes, photo replacement and account deletion also lock their User.
    profile = Profile.objects.filter(user=viewer).first()
    if not profile:
        raise ValueError("match_not_found")
    match = participant_match(profile, match_id)
    ids = [match.profile_a.user_id, match.profile_b.user_id]
    list(User.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    Match.objects.select_for_update().get(pk=match.pk)
    match, target, consent, digest, object_key = _scope(viewer, match_id)
    order = EarlyRevealOrder.objects.filter(
        viewer=viewer,
        match=match,
        target=target,
        owner_consent=consent,
        photo_digest=digest,
        status="granted",
        purchase__status="completed",
        purchase__user=viewer,
    ).first()
    if not order:
        raise ValueError("early_reveal_not_purchased")
    if store is None:
        from apps.profiles.storage import R2MediaStore

        store = R2MediaStore()
    url = store.presign_private(object_key, ttl_seconds=60)
    EarlyRevealOrder.objects.filter(pk=order.pk, first_viewed_at__isnull=True).update(
        first_viewed_at=timezone.now()
    )
    return {
        "profile_id": str(target.public_id),
        "real_avatar_url": url,
        "expires_in": 60,
        "access": "paid_photo_only",
    }
