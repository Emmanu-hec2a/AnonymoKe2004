from django.db import migrations, models


def price_early_reveal(apps, schema_editor):
    Product = apps.get_model("store", "Product")
    Product.objects.filter(kind="unmask_fast_track").update(is_active=False)
    Product.objects.update_or_create(code="unmask-fast-track", defaults={
        "name": "Instant photo reveal", "kind": "unmask_fast_track",
        "price_kes": 200, "duration_days": None, "is_active": False,
    })


class Migration(migrations.Migration):
    dependencies = [("store", "0005_paymentcallbacklog_attempts_and_more")]
    operations = [
        migrations.AddIndex(model_name="paymentcallbacklog", index=models.Index(
            fields=["next_attempt_at"], condition=models.Q(processed_at__isnull=True),
            name="payment_pending_recovery")),
        migrations.RunPython(price_early_reveal, migrations.RunPython.noop),
    ]
