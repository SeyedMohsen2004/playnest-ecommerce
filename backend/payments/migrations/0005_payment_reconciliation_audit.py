import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def mark_uncertain_for_review(apps, schema_editor):
    Payment = apps.get_model("payments", "Payment")
    Payment.objects.using(schema_editor.connection.alias).filter(
        attempt_lifecycle="uncertain"
    ).update(manual_review_required=True)


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0004_payment_attempt_lifecycle"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="payment",
            name="manual_review_required",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="payment",
            name="last_reconciliation_outcome",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="payment",
            name="last_reconciled_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="payment",
            name="manual_resolution_reason",
            field=models.CharField(blank=True, default="", max_length=500),
        ),
        migrations.AddField(
            model_name="payment",
            name="manual_resolution_evidence",
            field=models.CharField(blank=True, default="", max_length=1000),
        ),
        migrations.AddField(
            model_name="payment",
            name="manual_resolved_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="payment",
            name="manual_resolved_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="manually_resolved_payments",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(mark_uncertain_for_review, migrations.RunPython.noop),
    ]
