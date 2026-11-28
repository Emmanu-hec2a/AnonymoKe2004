import uuid

from django.conf import settings
from django.db import models
from django.db.models.functions import Now
from django.utils import timezone


class FinancialTransaction(models.Model):
    """Minimal retained financial record; intentionally survives account erasure."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    account_reference_hash = models.CharField(max_length=64)
    amount_kes = models.PositiveIntegerField()
    provider = models.CharField(max_length=32)
    provider_reference = models.CharField(max_length=128, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    retained_until = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["retained_until"])]


class Product(models.Model):
    class Kind(models.TextChoices):
        BOOST = "boost", "Boost"
        PREMIUM = "premium", "Premium"
        UNMASK_FAST_TRACK = "unmask_fast_track", "Fast-track unmask"
        VOUCHER = "voucher", "Voucher"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=120)
    price_kes = models.PositiveIntegerField()
    kind = models.CharField(max_length=32, choices=Kind.choices)
    duration_days = models.PositiveSmallIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["is_active", "kind"])]


class Purchase(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"
        EXPIRED = "expired", "Expired"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="purchases",
    )
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="purchases")
    amount_kes = models.PositiveIntegerField()
    phone_hash = models.CharField(max_length=64)
    phone_ciphertext = models.BinaryField(blank=True, default=bytes)
    idempotency_key = models.CharField(max_length=128)
    checkout_request_id = models.CharField(max_length=128, unique=True, null=True, blank=True)
    merchant_request_id = models.CharField(max_length=128, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    mpesa_receipt = models.CharField(max_length=64, unique=True, null=True, blank=True)
    result_code = models.IntegerField(null=True, blank=True)
    raw_callback = models.JSONField(default=dict, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "idempotency_key"], name="unique_user_purchase_idempotency"
            )
        ]
        indexes = [models.Index(fields=["user", "status", "created_at"])]


class Entitlement(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="entitlements"
    )
    kind = models.CharField(max_length=32, choices=Product.Kind.choices)
    quantity = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(null=True, blank=True)
    source_purchase = models.ForeignKey(
        Purchase, on_delete=models.PROTECT, related_name="entitlements"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source_purchase", "kind"], name="unique_source_entitlement_kind"
            )
        ]
        indexes = [models.Index(fields=["user", "kind", "expires_at"])]


class PaymentCallbackLog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    checkout_request_id = models.CharField(max_length=128, unique=True)
    payload = models.JSONField(default=dict)
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    payload_ciphertext = models.BinaryField(default=bytes, db_default=b"", blank=True)
    revision = models.PositiveIntegerField(default=0, db_default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_default=Now())
    lease_until = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0, db_default=0)
    last_error = models.CharField(max_length=64, blank=True, db_default="")

    class Meta:
        indexes = [
            models.Index(fields=["received_at", "processed_at"]),
            models.Index(
                fields=["next_attempt_at"],
                condition=models.Q(processed_at__isnull=True),
                name="payment_pending_recovery",
            ),
        ]


class EarlyRevealOrder(models.Model):
    """A one-way photo unlock, bound to a match, consent epoch and approved photo."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    purchase = models.OneToOneField(Purchase, on_delete=models.CASCADE, related_name="early_reveal")
    viewer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    match = models.ForeignKey("matching.Match", on_delete=models.SET_NULL, null=True, blank=True)
    target = models.ForeignKey("profiles.Profile", on_delete=models.SET_NULL, null=True, blank=True)
    owner_consent = models.ForeignKey(
        "compliance.ConsentRecord", on_delete=models.SET_NULL, null=True, blank=True
    )
    photo_digest = models.CharField(max_length=64, blank=True)
    status = models.CharField(
        max_length=24,
        default="reserved",
        choices=[
            ("reserved", "Waiting to initiate"),
            ("starting", "Initiating payment"),
            ("pending", "Waiting for payment"),
            ("payment_unknown", "Payment needs reconciliation"),
            ("granted", "Photo unlocked"),
            ("failed", "Payment failed"),
            ("expired", "Payment expired"),
            ("refund_review", "Refund review required"),
            ("refunded", "Refunded"),
        ],
    )
    failure_reason = models.CharField(max_length=64, blank=True)
    refund_reference = models.CharField(max_length=128, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    granted_at = models.DateTimeField(null=True, blank=True)
    first_viewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["status", "created_at"], name="early_reveal_recovery")]
        constraints = [
            models.UniqueConstraint(
                fields=["viewer", "match"],
                condition=models.Q(
                    status__in=["reserved", "starting", "pending", "payment_unknown"]
                ),
                name="one_pending_early_reveal",
            ),
            models.UniqueConstraint(
                fields=["viewer", "match", "owner_consent", "photo_digest"],
                condition=models.Q(status="granted"),
                name="one_paid_photo_per_consent",
            ),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.status == "refunded" and not self.refund_reference.strip():
            raise ValidationError(
                {"refund_reference": "Enter the confirmed merchant refund reference."}
            )

        if (
            self.status == "failed"
            and self.pk
            and not self.refund_reference.strip()
            and type(self).objects.filter(pk=self.pk, status="payment_unknown").exists()
        ):
            raise ValidationError(
                {
                    "refund_reference": (
                        "Enter the merchant reference confirming no payment was taken."
                    )
                }
            )
