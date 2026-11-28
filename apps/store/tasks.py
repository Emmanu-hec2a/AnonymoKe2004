from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from .models import Purchase


@shared_task(queue="default")
def expire_stale_purchases() -> int:
    cutoff = timezone.now() - timedelta(minutes=30)
    return (
        Purchase.objects.filter(status=Purchase.Status.PENDING, created_at__lt=cutoff)
        .exclude(early_reveal__isnull=False)
        .update(status=Purchase.Status.EXPIRED, updated_at=timezone.now())
    )


@shared_task(queue="default")
def initiate_early_reveal(order_id):
    return initiate_early_payment(order_id)


def initiate_early_payment(order_id, provider=None):
    from apps.core.crypto import decrypt_text
    from django.db import transaction

    from .early_reveal import _scope
    from .models import EarlyRevealOrder
    from .providers import PaymentProviderError, default_payment_provider

    with transaction.atomic():
        order = (
            EarlyRevealOrder.objects.select_for_update(of=("self",))
            .select_related("purchase", "viewer")
            .get(pk=order_id)
        )
        if order.status != "reserved":
            return
        try:
            match, target, consent, digest, _ = _scope(order.viewer, order.match_id)
            if match.state != "masked" or (target.pk, consent.pk, digest) != (
                order.target_id,
                order.owner_consent_id,
                order.photo_digest,
            ):
                raise ValueError("photo_visibility_changed")
        except (ValueError, AttributeError):
            order.status = "failed"
            order.failure_reason = "photo_visibility_changed"
            order.save(update_fields=["status", "failure_reason", "updated_at"])
            Purchase.objects.filter(pk=order.purchase_id).update(status="cancelled")
            return
        order.status = "starting"
        order.lease_until = timezone.now() + timedelta(seconds=60)
        order.save(update_fields=["status", "lease_until", "updated_at"])
        purchase = order.purchase
        phone = decrypt_text(bytes(purchase.phone_ciphertext))
    try:
        initiated = (provider or default_payment_provider()).initiate_stk(
            phone=phone, amount_kes=200, account_reference=str(purchase.pk)
        )
    except Exception as error:  # noqa: BLE001 - a timeout must never cause a second STK push
        known_rejection = isinstance(error, PaymentProviderError) and str(error) in {
            "daraja_not_configured",
            "daraja_rejected",
        }
        EarlyRevealOrder.objects.filter(pk=order_id, status="starting").update(
            status="failed" if known_rejection else "payment_unknown",
            lease_until=None,
            failure_reason="payment_rejected" if known_rejection else "payment_status_unknown",
        )
        if known_rejection:
            Purchase.objects.filter(pk=purchase.pk).update(status="failed")
        return
    with transaction.atomic():
        purchase = Purchase.objects.select_for_update().get(pk=purchase.pk)
        purchase.checkout_request_id = initiated.checkout_request_id
        purchase.merchant_request_id = initiated.merchant_request_id
        purchase.save(update_fields=["checkout_request_id", "merchant_request_id", "updated_at"])
        EarlyRevealOrder.objects.filter(
            pk=order_id, status__in=["starting", "payment_unknown"]
        ).update(status="pending", lease_until=None)


@shared_task(queue="default")
def reconcile_payment_callback(receipt_id):
    from .payment_inbox import reconcile_callback

    reconcile_callback(receipt_id)


@shared_task(queue="default")
def recover_early_reveal_payments():
    from django.db.models import Q

    from .models import EarlyRevealOrder, PaymentCallbackLog

    now = timezone.now()
    EarlyRevealOrder.objects.filter(status="starting", lease_until__lt=now).update(
        status="payment_unknown", failure_reason="payment_status_unknown", lease_until=None
    )
    EarlyRevealOrder.objects.filter(status="pending", purchase__status="expired").update(
        status="expired"
    )
    for order_id in EarlyRevealOrder.objects.filter(status="reserved").values_list("pk", flat=True)[
        :100
    ]:
        initiate_early_reveal.delay(str(order_id))
    for receipt_id in (
        PaymentCallbackLog.objects.filter(processed_at__isnull=True, next_attempt_at__lte=now)
        .exclude(payload_ciphertext=b"")
        .filter(Q(lease_until__isnull=True) | Q(lease_until__lt=now))
        .values_list("pk", flat=True)[:100]
    ):
        reconcile_payment_callback.delay(str(receipt_id))
    pending = EarlyRevealOrder.objects.filter(
        status="pending",
        created_at__lt=now - timedelta(minutes=2),
        purchase__checkout_request_id__isnull=False,
    ).filter(Q(lease_until__isnull=True) | Q(lease_until__lte=now))
    for order_id in pending.values_list("pk", flat=True)[:100]:
        reconcile_early_payment.delay(str(order_id))

    # Keep only minimal reconciliation references after the troubleshooting window.
    PaymentCallbackLog.objects.filter(received_at__lt=now - timedelta(days=30)).exclude(
        payload_ciphertext=b""
    ).update(payload_ciphertext=b"", last_error="proof_retention_expired")


@shared_task(queue="default")
def reconcile_early_payment(order_id):
    return query_early_payment(order_id)


def query_early_payment(order_id, provider=None):
    from django.db import transaction

    from .models import EarlyRevealOrder
    from .providers import default_payment_provider

    with transaction.atomic():
        order = (
            EarlyRevealOrder.objects.select_for_update()
            .filter(pk=order_id, status="pending")
            .first()
        )
        now = timezone.now()
        if not order or (order.lease_until and order.lease_until > now):
            return
        if not order.purchase.checkout_request_id:
            return
        checkout = order.purchase.checkout_request_id
        purchase_id = order.purchase_id
        order.lease_until = now + timedelta(seconds=90)
        order.save(update_fields=["lease_until"])
    try:
        result = (provider or default_payment_provider()).query_transaction(
            checkout_request_id=checkout
        )
    except Exception:  # noqa: BLE001 - never expire a purchase during a provider outage
        return
    with transaction.atomic():
        # Match callback processing's purchase-before-order lock ordering.
        purchase = Purchase.objects.select_for_update().get(pk=purchase_id)
        order = EarlyRevealOrder.objects.select_for_update().get(pk=order_id)
        if order.status != "pending" or purchase.status != "pending":
            return
        if result.completed:
            # STK query confirms funds but does not include the receipt metadata
            # required for scoped fulfillment. Await the callback or merchant review.
            order.status = "payment_unknown"
            order.failure_reason = "confirmed_payment_receipt_missing"
        elif result.result_code not in (None, 1037):
            order.status = "failed"
            purchase.status = "failed"
            purchase.result_code = result.result_code
        elif order.created_at < timezone.now() - timedelta(minutes=30):
            order.status = "expired"
            purchase.status = "expired"
        order.lease_until = timezone.now() + timedelta(seconds=60)
        order.save(update_fields=["status", "failure_reason", "lease_until", "updated_at"])
        purchase.save(update_fields=["status", "result_code", "updated_at"])
