from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction

from .models import EarlyRevealOrder, PaymentCallbackLog, Purchase


@admin.register(EarlyRevealOrder)
class EarlyRevealOrderAdmin(admin.ModelAdmin):
    list_display = ["id", "purchase_id", "status", "failure_reason", "created_at"]
    list_filter = ["status", "failure_reason"]
    search_fields = ["id", "purchase__id", "purchase__mpesa_receipt"]
    fields = ["id", "purchase", "status", "failure_reason", "refund_reference", "created_at"]
    readonly_fields = ["id", "purchase", "failure_reason", "created_at"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "refund_reference" and field:
            field.label = "Merchant resolution or refund reference"
        return field

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        purchase_id = EarlyRevealOrder.objects.values_list("purchase_id", flat=True).get(pk=obj.pk)
        purchase = Purchase.objects.select_for_update().get(pk=purchase_id)
        previous = EarlyRevealOrder.objects.select_for_update().get(pk=obj.pk)
        confirmed_no_debit = (
            previous.status == "payment_unknown"
            and obj.status == "failed"
            and purchase.status == "pending"
        )
        confirmed_refund = (
            previous.status in ["refund_review", "payment_unknown", "granted"]
            and obj.status == "refunded"
        )
        if not (confirmed_no_debit or confirmed_refund):
            raise PermissionDenied(
                "Only confirmed merchant resolutions can be recorded here. "
                "Photo access cannot be granted."
            )
        previous.status = obj.status
        previous.refund_reference = obj.refund_reference.strip()
        previous.full_clean()
        if confirmed_no_debit:
            previous.failure_reason = "merchant_confirmed_no_payment"
            purchase.status = "failed"
        elif purchase.status == "pending":
            purchase.status = "cancelled"
        purchase.save(update_fields=["status", "updated_at"])
        previous.save(update_fields=["status", "failure_reason", "refund_reference", "updated_at"])


@admin.register(PaymentCallbackLog)
class PaymentCallbackLogAdmin(admin.ModelAdmin):
    list_display = ["checkout_request_id", "processed_at", "attempts", "last_error", "received_at"]
    list_filter = ["last_error"]
    search_fields = ["checkout_request_id"]
    exclude = ["payload_ciphertext"]

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
