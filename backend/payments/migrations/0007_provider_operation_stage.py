from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("payments", "0006_provider_operation_lease")]

    operations = [
        migrations.AddField(
            model_name="payment",
            name="provider_operation_stage",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
    ]
