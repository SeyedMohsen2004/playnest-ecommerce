from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0015_order_shipping_city_province"),
        ("payments", "0002_payment_verification_fields"),
    ]

    operations = [
        migrations.CreateModel(
            name="PaymentSettings",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "online_discount_percentage",
                    models.PositiveSmallIntegerField(
                        default=0,
                        validators=[MinValueValidator(0), MaxValueValidator(100)],
                        verbose_name="درصد تخفیف پرداخت آنلاین",
                        help_text=(
                            "این درصد فقط پس از تخفیف کوپن و روی مبلغ کالاها "
                            "اعمال می‌شود."
                        ),
                    ),
                ),
                (
                    "updated_at",
                    models.DateTimeField(auto_now=True, verbose_name="آخرین بروزرسانی"),
                ),
            ],
            options={
                "verbose_name": "تنظیمات پرداخت",
                "verbose_name_plural": "تنظیمات پرداخت",
                "constraints": [
                    models.CheckConstraint(
                        condition=Q(pk=1), name="payment_settings_singleton_pk"
                    ),
                    models.CheckConstraint(
                        condition=Q(online_discount_percentage__gte=0)
                        & Q(online_discount_percentage__lte=100),
                        name="payment_discount_percentage_range",
                    ),
                ],
            },
        ),
        migrations.AddField(
            model_name="payment",
            name="subtotal_amount",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="payment",
            name="coupon_discount_amount",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="payment",
            name="online_discount_percentage",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="payment",
            name="online_discount_amount",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="payment",
            name="shipping_amount",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="payment",
            name="gateway_token",
            field=models.CharField(blank=True, default="", max_length=500),
        ),
        migrations.AddField(
            model_name="payment",
            name="payment_page_url",
            field=models.URLField(blank=True, default="", max_length=1000),
        ),
        migrations.AddField(
            model_name="payment",
            name="transaction_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="payment",
            name="provider_transaction_id",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.AlterField(
            model_name="payment",
            name="gateway",
            field=models.CharField(
                choices=[("zarinpal", "ZarinPal"), ("torobpay", "TorobPay")],
                default="zarinpal",
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="payment",
            constraint=models.UniqueConstraint(
                condition=~Q(transaction_id=""),
                fields=("transaction_id",),
                name="unique_payment_transaction_id_nonempty",
            ),
        ),
    ]
