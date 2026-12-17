from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0014_order_postal_tracking_code")]

    operations = [
        migrations.AddField(
            model_name="order",
            name="shipping_city",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.AddField(
            model_name="order",
            name="shipping_province",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
    ]
