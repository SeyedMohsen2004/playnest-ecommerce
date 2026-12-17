from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Q

from products.models import Product


class ShippingSettings(models.Model):
    SINGLETON_PK = 1
    DEFAULT_TABRIZ_SHIPPING_FEE = 50_000
    DEFAULT_NATIONWIDE_SHIPPING_FEE = 50_000

    tabriz_shipping_fee = models.PositiveBigIntegerField(
        default=DEFAULT_TABRIZ_SHIPPING_FEE,
        verbose_name="هزینه ارسال داخل تبریز",
    )
    nationwide_shipping_fee = models.PositiveBigIntegerField(
        default=DEFAULT_NATIONWIDE_SHIPPING_FEE,
        verbose_name="هزینه ارسال سایر نقاط کشور",
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="آخرین بروزرسانی",
    )

    class Meta:
        verbose_name = "تنظیمات هزینه ارسال"
        verbose_name_plural = "تنظیمات هزینه ارسال"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(pk=1),
                name="shipping_settings_singleton_pk",
            )
        ]

    def __str__(self):
        return self._meta.verbose_name

    def save(self, *args, **kwargs):
        self.pk = self.SINGLETON_PK
        self.full_clean()
        return super().save(*args, **kwargs)

    @classmethod
    def load(cls, *, for_update=False):
        queryset = cls.objects
        if for_update:
            queryset = queryset.select_for_update()
        settings_obj, _created = queryset.get_or_create(pk=cls.SINGLETON_PK)
        return settings_obj


class Coupon(models.Model):
    class DiscountType(models.TextChoices):
        PERCENTAGE = "percentage", "Percentage"
        FIXED = "fixed", "Fixed"

    code = models.CharField(max_length=50, unique=True)
    discount_type = models.CharField(max_length=20, choices=DiscountType.choices)
    discount_value = models.PositiveIntegerField()
    max_discount_amount = models.PositiveIntegerField(blank=True, null=True)
    min_order_amount = models.PositiveIntegerField(default=0)
    usage_limit = models.PositiveIntegerField(blank=True, null=True)
    per_user_usage_limit = models.PositiveIntegerField(blank=True, null=True)
    used_count = models.PositiveIntegerField(default=0)
    starts_at = models.DateTimeField(blank=True, null=True)
    expires_at = models.DateTimeField(blank=True, null=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("code",)
        constraints = [
            models.CheckConstraint(
                condition=models.Q(discount_type="fixed")
                | models.Q(discount_value__lte=100),
                name="coupon_percentage_maximum_100",
            ),
            models.CheckConstraint(
                condition=Q(usage_limit__isnull=True)
                | Q(used_count__lte=F("usage_limit")),
                name="coupon_used_count_within_limit",
            ),
            models.CheckConstraint(
                condition=Q(per_user_usage_limit__isnull=True)
                | Q(per_user_usage_limit__gte=1),
                name="coupon_per_user_usage_limit_positive",
            ),
        ]

    def __str__(self):
        return self.code

    def clean(self):
        super().clean()
        if (
            self.discount_type == self.DiscountType.PERCENTAGE
            and self.discount_value > 100
        ):
            raise ValidationError(
                {"discount_value": "Percentage discount cannot exceed 100."}
            )


class Cart(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="cart",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Cart for {self.user}"

    @property
    def subtotal(self):
        return sum(item.subtotal for item in self.items.select_related("product"))

    @property
    def total_items(self):
        return sum(item.quantity for item in self.items.all())


class CartItem(models.Model):
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="cart_items",
    )
    quantity = models.PositiveIntegerField(validators=(MinValueValidator(1),))
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at",)
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1),
                name="cart_item_quantity_minimum_one",
            ),
            models.UniqueConstraint(
                fields=("cart", "product"),
                name="unique_product_per_cart",
            ),
        ]

    def __str__(self):
        return f"{self.quantity} x {self.product}"

    def clean(self):
        super().clean()
        errors = {}
        if not self.product.is_active:
            errors["product"] = "Inactive products cannot be added to a cart."
        if self.quantity > self.product.stock:
            errors["quantity"] = "Quantity cannot exceed available stock."
        if errors:
            raise ValidationError(errors)

    @property
    def subtotal(self):
        return self.unit_price * self.quantity

    @property
    def unit_price(self):
        return self.product.final_price


class Order(models.Model):
    class ShippingZone(models.TextChoices):
        TABRIZ = "tabriz", "داخل تبریز"
        NATIONWIDE = "nationwide", "سایر نقاط کشور"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PAYMENT_FAILED = "payment_failed", "Payment failed"
        PAID = "paid", "Paid"
        PROCESSING = "processing", "Processing"
        SHIPPED = "shipped", "Shipped"
        DELIVERED = "delivered", "Delivered"
        CANCELLED = "cancelled", "Cancelled"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="orders",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )
    stock_reduced = models.BooleanField(default=False)
    requires_manual_review = models.BooleanField(default=False)
    manual_review_reason = models.TextField(blank=True, default="")
    coupon = models.ForeignKey(
        Coupon,
        on_delete=models.PROTECT,
        related_name="orders",
        blank=True,
        null=True,
    )
    subtotal_amount = models.PositiveBigIntegerField(default=0)
    discount_amount = models.PositiveBigIntegerField(default=0)
    shipping_zone = models.CharField(
        max_length=20,
        choices=ShippingZone.choices,
        blank=True,
        null=True,
    )
    shipping_cost = models.PositiveBigIntegerField(default=0)
    total_amount = models.PositiveBigIntegerField(default=0)
    shipping_address = models.TextField()
    postal_code = models.CharField(max_length=20)
    recipient_name = models.CharField(max_length=255)
    recipient_phone = models.CharField(max_length=20)
    shipping_city = models.CharField(max_length=100, blank=True, default="")
    shipping_province = models.CharField(max_length=100, blank=True, default="")
    postal_tracking_code = models.CharField(
        "کد رهگیری پستی",
        max_length=100,
        blank=True,
        default="",
        help_text=(
            "کد رهگیری پس از تغییر وضعیت سفارش به ارسال‌شده "
            "برای مشتری نمایش داده می‌شود."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"Order #{self.pk}"

    def mark_as_paid(self):
        from orders.services import mark_order_as_paid

        return mark_order_as_paid(self)

    def save(self, *args, **kwargs):
        from orders.tracking import normalize_postal_tracking_code

        update_fields = kwargs.get("update_fields")
        if update_fields is None or "postal_tracking_code" in update_fields:
            self.postal_tracking_code = normalize_postal_tracking_code(
                self.postal_tracking_code
            )
        return super().save(*args, **kwargs)


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="order_items",
    )
    product_name = models.CharField(max_length=255)
    product_price = models.PositiveBigIntegerField()
    quantity = models.PositiveIntegerField(validators=(MinValueValidator(1),))
    line_total = models.PositiveBigIntegerField()
    cart_item_id_snapshot = models.PositiveBigIntegerField(blank=True, null=True)

    class Meta:
        ordering = ("id",)

    def __str__(self):
        return f"{self.quantity} x {self.product_name}"


class CouponRedemption(models.Model):
    class State(models.TextChoices):
        RESERVED = "reserved", "Reserved"
        CONSUMED = "consumed", "Consumed"
        RELEASED = "released", "Released"

    coupon = models.ForeignKey(
        Coupon,
        on_delete=models.PROTECT,
        related_name="redemptions",
    )
    order = models.OneToOneField(
        Order,
        on_delete=models.CASCADE,
        related_name="coupon_redemption",
    )
    state = models.CharField(
        max_length=20,
        choices=State.choices,
        default=State.RESERVED,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("id",)
        indexes = [
            models.Index(
                fields=("coupon", "state"),
                name="coupon_redemption_state_idx",
            )
        ]

    def __str__(self):
        return f"{self.coupon.code} for order #{self.order_id}: {self.state}"


class CouponValidationThrottle(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="coupon_validation_throttle",
    )
    attempt_count = models.PositiveIntegerField(default=0)
    window_started_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Coupon validation throttle for user #{self.user_id}"
