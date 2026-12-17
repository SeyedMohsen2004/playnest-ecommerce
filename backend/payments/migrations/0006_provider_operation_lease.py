from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("payments", "0005_payment_reconciliation_audit")]

    operations = [
        migrations.AddField(
            model_name="payment",
            name="provider_operation_token",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="payment",
            name="provider_operation_lease_until",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
