from django.conf import settings
from django.db import models
from django.db.models import Q
from django.core.validators import MaxValueValidator, MinValueValidator

from orders.models import Order


class PaymentSettings(models.Model):
    SINGLETON_PK = 1

    online_discount_percentage = models.PositiveSmallIntegerField(
        default=0,
        validators=(MinValueValidator(0), MaxValueValidator(100)),
        verbose_name="درصد تخفیف پرداخت آنلاین",
        help_text="این درصد فقط پس از تخفیف کوپن و روی مبلغ کالاها اعمال می‌شود.",
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name="آخرین بروزرسانی")

    class Meta:
        verbose_name = "تنظیمات پرداخت"
        verbose_name_plural = "تنظیمات پرداخت"
        constraints = [
            models.CheckConstraint(
                condition=Q(pk=1), name="payment_settings_singleton_pk"
            ),
            models.CheckConstraint(
                condition=Q(online_discount_percentage__gte=0)
                & Q(online_discount_percentage__lte=100),
                name="payment_discount_percentage_range",
            ),
        ]

    def save(self, *args, **kwargs):
        self.pk = self.SINGLETON_PK
        self.full_clean()
        return super().save(*args, **kwargs)

    @classmethod
    def load(cls, *, for_update=False):
        queryset = cls.objects
        if for_update:
            queryset = queryset.select_for_update()
        return queryset.get_or_create(pk=cls.SINGLETON_PK)[0]


class Payment(models.Model):
    class AttemptLifecycle(models.TextChoices):
        OPEN = "open", "Open"
        UNCERTAIN = "uncertain", "Uncertain"
        TERMINAL = "terminal", "Terminal"

    class RequestStage(models.TextChoices):
        NOT_STARTED = "not_started", "Not started"
        ELIGIBILITY_CHECK = "eligibility_check", "Eligibility check"
        CREATE_REQUEST_SENT = "create_request_sent", "Create request sent"
        AUTHORITY_OR_TOKEN_RECEIVED = (
            "authority_or_token_received",
            "Gateway handle received",
        )

    class Gateway(models.TextChoices):
        ZARINPAL = "zarinpal", "ZarinPal"
        TOROBPAY = "torobpay", "TorobPay"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PAID = "paid", "Paid"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="payments",
    )
    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        related_name="payments",
    )
    gateway = models.CharField(
        max_length=20,
        choices=Gateway.choices,
        default=Gateway.ZARINPAL,
    )
    amount = models.PositiveIntegerField()
    subtotal_amount = models.PositiveBigIntegerField(default=0)
    coupon_discount_amount = models.PositiveBigIntegerField(default=0)
    online_discount_percentage = models.PositiveSmallIntegerField(default=0)
    online_discount_amount = models.PositiveBigIntegerField(default=0)
    shipping_amount = models.PositiveBigIntegerField(default=0)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )
    attempt_lifecycle = models.CharField(
        max_length=12,
        choices=AttemptLifecycle.choices,
        default=AttemptLifecycle.OPEN,
    )
    request_stage = models.CharField(
        max_length=32,
        choices=RequestStage.choices,
        default=RequestStage.NOT_STARTED,
    )
    authority = models.CharField(max_length=100, blank=True, null=True, unique=True)
    gateway_token = models.CharField(max_length=500, blank=True, default="")
    payment_page_url = models.URLField(max_length=1000, blank=True, default="")
    transaction_id = models.CharField(max_length=64, blank=True, default="")
    provider_transaction_id = models.CharField(max_length=100, blank=True, default="")
    status_from_gateway = models.CharField(max_length=50, blank=True, default="")
    gateway_code = models.IntegerField(blank=True, null=True)
    gateway_message = models.CharField(max_length=255, blank=True, default="")
    ref_id = models.CharField(max_length=100, blank=True, null=True)
    card_pan = models.CharField(max_length=30, blank=True, null=True)
    card_hash = models.CharField(max_length=128, blank=True, default="")
    fee = models.PositiveBigIntegerField(blank=True, null=True)
    fee_type = models.CharField(max_length=50, blank=True, default="")
    gateway_response = models.JSONField(default=dict, blank=True)
    manual_review_required = models.BooleanField(default=False)
    last_reconciliation_outcome = models.CharField(
        max_length=64, blank=True, default=""
    )
    last_reconciled_at = models.DateTimeField(blank=True, null=True)
    provider_operation_token = models.UUIDField(blank=True, null=True)
    provider_operation_lease_until = models.DateTimeField(blank=True, null=True)
    provider_operation_stage = models.CharField(max_length=32, blank=True, default="")
    manual_resolution_reason = models.CharField(max_length=500, blank=True, default="")
    manual_resolution_evidence = models.CharField(
        max_length=1000, blank=True, default=""
    )
    manual_resolved_at = models.DateTimeField(blank=True, null=True)
    manual_resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="manually_resolved_payments",
    )
    cart_finalized = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    paid_at = models.DateTimeField(blank=True, null=True)
    verified_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.CheckConstraint(
                condition=Q(attempt_lifecycle__in=("open", "uncertain", "terminal")),
                name="payment_attempt_lifecycle_valid",
            ),
            models.CheckConstraint(
                condition=Q(
                    request_stage__in=(
                        "not_started",
                        "eligibility_check",
                        "create_request_sent",
                        "authority_or_token_received",
                    )
                ),
                name="payment_request_stage_valid",
            ),
            models.UniqueConstraint(
                fields=("order",),
                condition=Q(attempt_lifecycle__in=("open", "uncertain")),
                name="unique_unresolved_payment_attempt_per_order",
            ),
            models.UniqueConstraint(
                fields=("order",),
                condition=Q(status="pending"),
                name="unique_pending_payment_per_order",
            ),
            models.UniqueConstraint(
                fields=("transaction_id",),
                condition=~Q(transaction_id=""),
                name="unique_payment_transaction_id_nonempty",
            ),
        ]

    def __str__(self):
        return f"Payment #{self.pk} for order #{self.order_id}"
