import json
import logging
from datetime import timedelta

from apps.core.crypto import decrypt_text, encrypt_text
from django.db import transaction
from django.utils import timezone

from .models import EarlyRevealOrder, PaymentCallbackLog
from .services import _callback_details, _redact_callback, process_daraja_callback

logger = logging.getLogger("anonymoke.store")


@transaction.atomic
def receive_callback(payload):
    if len(json.dumps(payload)) > 16384:
        raise ValueError("callback_too_large")
    body = payload.get("Body")
    if not isinstance(body, dict):
        raise ValueError("callback_invalid")
    callback = body.get("stkCallback", {})
    if not isinstance(callback, dict):
        raise ValueError("callback_invalid")
    checkout = callback.get("CheckoutRequestID")
    if not isinstance(checkout, str) or not checkout or len(checkout) > 128:
        raise ValueError("callback_invalid")
    try:
        int(callback["ResultCode"])
    except (KeyError, ValueError, TypeError) as error:
        raise ValueError("callback_invalid") from error
    metadata = callback.get("CallbackMetadata", {})
    if not isinstance(metadata, dict) or not isinstance(metadata.get("Item", []), list):
        raise ValueError("callback_invalid")
    if len(metadata.get("Item", [])) > 20:
        raise ValueError("callback_invalid")
    row, _ = PaymentCallbackLog.objects.get_or_create(checkout_request_id=checkout)
    row = PaymentCallbackLog.objects.select_for_update().get(pk=row.pk)
    redacted = _redact_callback(payload)
    receipt = str(_callback_details(payload).get("MpesaReceiptNumber", ""))
    if receipt.isalnum() and len(receipt) <= 64:
        redacted["receipt_reference"] = receipt
    # Encrypt the short-lived callback proof. Never log or expose phone metadata.
    row.payload = redacted
    safe_callback = {
        key: callback.get(key)
        for key in ["CheckoutRequestID", "MerchantRequestID", "ResultCode", "ResultDesc"]
    }
    safe_callback["ResultDesc"] = str(safe_callback["ResultDesc"] or "")[:500]
    safe_callback["CallbackMetadata"] = {
        "Item": [
            item
            for item in metadata.get("Item", [])
            if isinstance(item, dict)
            and item.get("Name")
            in ["Amount", "PhoneNumber", "MpesaReceiptNumber", "TransactionDate"]
        ]
    }
    row.payload_ciphertext = encrypt_text(json.dumps({"Body": {"stkCallback": safe_callback}}))
    row.revision += 1
    row.processed_at = None
    row.next_attempt_at = timezone.now()
    row.attempts = 0
    row.last_error = ""
    row.save()

    def dispatch():
        try:
            from .tasks import reconcile_payment_callback

            reconcile_payment_callback.delay(str(row.pk))
        except Exception:  # noqa: BLE001 - committed inbox recovered by beat
            logger.warning("payment_callback_queued_for_recovery")

    transaction.on_commit(dispatch)
    return row


def reconcile_callback(receipt_id, provider=None):
    with transaction.atomic():
        row = PaymentCallbackLog.objects.select_for_update().get(pk=receipt_id)
        now = timezone.now()
        if row.processed_at or not row.payload_ciphertext or row.next_attempt_at > now:
            return
        if row.lease_until and row.lease_until > now:
            return
        row.lease_until = now + timedelta(seconds=60)
        row.attempts += 1
        row.save(update_fields=["lease_until", "attempts"])
        revision, attempts = row.revision, row.attempts
        payload = json.loads(decrypt_text(bytes(row.payload_ciphertext)))
    error = ""
    purchase = None
    try:
        purchase = process_daraja_callback(payload=payload, provider=provider, record_log=False)
        if purchase is None:
            error = "checkout_not_linked_yet"
        elif purchase.status == "pending" and purchase.result_code in (None, 1037):
            error = "provider_confirmation_pending"
        if purchase:
            EarlyRevealOrder.objects.filter(
                purchase=purchase,
                status__in=["reserved", "starting", "pending", "payment_unknown"],
                purchase__status__in=["failed", "cancelled"],
            ).update(status="failed")
    except Exception as exception:  # noqa: BLE001 - durable retry, no callback data in logs
        error = (
            str(exception)
            if isinstance(exception, ValueError)
            else "provider_temporarily_unavailable"
        )
        logger.warning("payment_reconciliation_pending error_type=%s", type(exception).__name__)
        if isinstance(exception, ValueError) and str(exception) == "receipt_already_used":
            from .models import Purchase

            conflict = Purchase.objects.filter(checkout_request_id=row.checkout_request_id).first()
            EarlyRevealOrder.objects.filter(purchase=conflict).exclude(status="granted").update(
                status="refund_review", failure_reason="receipt_conflict"
            )
    with transaction.atomic():
        row = PaymentCallbackLog.objects.select_for_update().get(pk=receipt_id)
        row.lease_until = None
        if row.revision != revision:
            row.next_attempt_at = timezone.now()
        elif error:
            row.last_error = error[:64]
            row.next_attempt_at = timezone.now() + timedelta(
                seconds=min(3600, 15 * 2 ** min(attempts, 8))
            )
        else:
            row.processed_at = timezone.now()
            row.payload_ciphertext = b""
            row.last_error = ""
        row.save()
