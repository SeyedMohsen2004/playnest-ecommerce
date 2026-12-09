from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html

from orders.models import Cart, CartItem, Coupon, Order, OrderItem, ShippingSettings
from orders.services import (
    OrderCancellationNotAllowed,
    cancel_order,
    notify_order_status_after_commit,
    transition_fulfillment_orders,
    update_order_postal_tracking,
)
from orders.tracking import normalize_postal_tracking_code
from payments.models import Payment
from payments.services.zarinpal import mask_card_pan


class OrderStatusFilter(admin.SimpleListFilter):
    title = "وضعیت سفارش"
    parameter_name = "status"

    def lookups(self, request, model_admin):
        return (
            (Order.Status.PENDING, "در انتظار پرداخت"),
            (Order.Status.PAYMENT_FAILED, "پرداخت ناموفق"),
            (Order.Status.PAID, "پرداخت موفق، در انتظار تایید فروشگاه"),
            (Order.Status.PROCESSING, "تایید شده و در حال آماده‌سازی"),
            (Order.Status.SHIPPED, "ارسال شده"),
            (Order.Status.DELIVERED, "تحویل داده شده"),
            (Order.Status.CANCELLED, "لغو شده"),
        )

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(status=self.value())
        return queryset


class PaymentStatusFilter(admin.SimpleListFilter):
    title = "وضعیت پرداخت"
    parameter_name = "payment_status"

    def lookups(self, request, model_admin):
        return (
            (Payment.Status.PENDING, "در انتظار پرداخت"),
            (Payment.Status.PAID, "پرداخت شده"),
            (Payment.Status.FAILED, "ناموفق"),
            (Payment.Status.CANCELLED, "لغو شده"),
        )

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(payments__status=self.value()).distinct()
        return queryset


@admin.register(ShippingSettings)
class ShippingSettingsAdmin(admin.ModelAdmin):
    fields = (
        "tabriz_shipping_fee",
        "nationwide_shipping_fee",
        "updated_at",
    )
    readonly_fields = ("updated_at",)
    list_display = (
        "tabriz_shipping_fee",
        "nationwide_shipping_fee",
        "updated_at",
    )

    def has_add_permission(self, request):
        return not ShippingSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            return super().changelist_view(request, extra_context=extra_context)
        shipping_settings = ShippingSettings.load()
        return HttpResponseRedirect(
            reverse(
                "admin:orders_shippingsettings_change",
                args=(shipping_settings.pk,),
            )
        )


@admin.register(Coupon)
class CouponAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "discount_type",
        "discount_value",
        "max_discount_amount",
        "min_order_amount",
        "global_limit",
        "per_user_limit",
        "used_count",
        "starts_at",
        "ends_at",
        "is_active",
    )
    search_fields = ("code",)
    list_filter = ("discount_type", "is_active", "starts_at", "expires_at")
    readonly_fields = ("used_count", "created_at", "updated_at")
    ordering = ("-is_active", "code")
    date_hierarchy = "created_at"
    fieldsets = (
        ("Coupon", {"fields": ("code", "is_active")}),
        (
            "Discount rules",
            {
                "fields": (
                    "discount_type",
                    "discount_value",
                    "max_discount_amount",
                    "min_order_amount",
                )
            },
        ),
        (
            "Usage",
            {
                "fields": (
                    "usage_limit",
                    "per_user_usage_limit",
                    "used_count",
                ),
                "description": (
                    "برای کمپین‌های محدود، سقف کلی و سقف هر کاربر را مشخص کنید. "
                    "مقدار خالی به معنی نامحدود است."
                ),
            },
        ),
        (
            "Schedule",
            {
                "fields": ("starts_at", "expires_at"),
                "description": (
                    "کوپن فعال بدون تاریخ انقضا تا زمان غیرفعال‌سازی دستی "
                    "معتبر می‌ماند."
                ),
            },
        ),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    @admin.display(description="Ends at", ordering="expires_at")
    def ends_at(self, obj):
        if obj.expires_at:
            return obj.expires_at
        return "بدون انقضا ⚠" if obj.is_active else "بدون انقضا"

    @admin.display(description="Global limit", ordering="usage_limit")
    def global_limit(self, obj):
        if obj.usage_limit is not None:
            return obj.usage_limit
        return "نامحدود ⚠" if obj.is_active else "نامحدود"

    @admin.display(description="Per-user limit", ordering="per_user_usage_limit")
    def per_user_limit(self, obj):
        limit = obj.per_user_usage_limit
        if limit is not None:
            return limit
        return "نامحدود ⚠" if obj.is_active else "نامحدود"


class CartItemInline(admin.TabularInline):
    model = CartItem
    extra = 0
    readonly_fields = ("created_at",)
    fields = ("product", "quantity", "created_at")
    autocomplete_fields = ("product",)


@admin.register(Cart)
class CartAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "total_items", "subtotal", "created_at", "updated_at")
    search_fields = ("user__phone_number", "user__first_name", "user__last_name")
    list_filter = ("created_at", "updated_at")
    list_select_related = ("user",)
    readonly_fields = ("created_at", "updated_at")
    autocomplete_fields = ("user",)
    inlines = (CartItemInline,)
    date_hierarchy = "created_at"


@admin.register(CartItem)
class CartItemAdmin(admin.ModelAdmin):
    list_display = ("id", "cart", "product", "quantity", "created_at")
    search_fields = (
        "cart__user__phone_number",
        "product__name",
        "product__sku",
    )
    list_filter = ("created_at",)
    list_select_related = ("cart", "cart__user", "product")
    autocomplete_fields = ("cart", "product")
    readonly_fields = ("created_at",)


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    show_change_link = False
    fields = (
        "product_thumbnail",
        "product",
        "product_name",
        "quantity",
        "product_price",
        "line_total",
        "current_stock",
    )
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("product")
            .prefetch_related("product__images")
        )

    @admin.display(description="تصویر محصول")
    def product_thumbnail(self, obj):
        image = next(iter(obj.product.images.all()), None)
        if image is None or not image.image:
            return "—"
        try:
            image_url = image.image.url
        except ValueError:
            return "—"
        return format_html(
            '<img src="{}" alt="" style="width:48px;height:48px;object-fit:cover;'
            'border-radius:8px" />',
            image_url,
        )

    @admin.display(description="موجودی فعلی", ordering="product__stock")
    def current_stock(self, obj):
        return obj.product.stock


class PaymentInline(admin.TabularInline):
    model = Payment
    extra = 0
    can_delete = False
    show_change_link = True
    fields = (
        "status_badge",
        "authority",
        "ref_id",
        "masked_card_pan",
        "gateway_code",
        "gateway_message",
        "fee",
        "verified_at",
        "created_at",
    )
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="وضعیت پرداخت")
    def status_badge(self, obj):
        labels = {
            Payment.Status.PENDING: "در انتظار پرداخت",
            Payment.Status.PAID: "پرداخت شده",
            Payment.Status.FAILED: "ناموفق",
            Payment.Status.CANCELLED: "لغو شده",
        }
        colors = {
            Payment.Status.PENDING: ("#92400e", "#fef3c7"),
            Payment.Status.PAID: ("#166534", "#dcfce7"),
            Payment.Status.FAILED: ("#991b1b", "#fee2e2"),
            Payment.Status.CANCELLED: ("#4b5563", "#e5e7eb"),
        }
        foreground, background = colors[obj.status]
        return OrderAdmin._badge(labels[obj.status], foreground, background)

    @admin.display(description="شماره کارت")
    def masked_card_pan(self, obj):
        return mask_card_pan(obj.card_pan) or "—"


class OrderAdminForm(forms.ModelForm):
    class Meta:
        model = Order
        fields = "__all__"
        field_classes = {"postal_tracking_code": forms.CharField}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "postal_tracking_code" in self.fields:
            self.fields["postal_tracking_code"].strip = False

    def clean_postal_tracking_code(self):
        return normalize_postal_tracking_code(
            self.cleaned_data["postal_tracking_code"],
            required=self.instance.status == Order.Status.SHIPPED,
        )


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    form = OrderAdminForm
    list_display = (
        "order_number",
        "customer_full_name",
        "customer_phone",
        "recipient_name",
        "recipient_phone",
        "shipping_zone_label",
        "formatted_shipping_cost",
        "formatted_total_amount",
        "status_badge",
        "payment_status_badge",
        "created_at",
        "manual_review_badge",
    )
    search_fields = (
        "=id",
        "user__phone_number",
        "user__first_name",
        "user__last_name",
        "recipient_name",
        "recipient_phone",
        "postal_code",
        "shipping_address",
        "payments__ref_id",
        "payments__authority",
    )
    list_filter = (
        OrderStatusFilter,
        PaymentStatusFilter,
        "shipping_zone",
        "stock_reduced",
        "requires_manual_review",
        "created_at",
    )
    list_select_related = ("user", "coupon")
    readonly_fields = (
        "order_number",
        "status",
        "status_badge",
        "user",
        "customer_full_name",
        "customer_phone",
        "created_at",
        "updated_at",
        "total_amount",
        "subtotal_amount",
        "discount_amount",
        "shipping_zone",
        "shipping_cost",
        "coupon",
        "coupon_usage",
        "payment_status_badge",
        "payment_authority",
        "payment_ref_id",
        "payment_card_pan",
        "payment_gateway_code",
        "payment_fee",
        "payment_verified_at",
        "stock_reduced",
        "manual_review_reason",
    )
    inlines = (OrderItemInline, PaymentInline)
    actions = (
        "mark_as_processing",
        "mark_as_shipped",
        "mark_as_delivered",
        "mark_as_cancelled",
    )
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    fieldsets = (
        (
            "شناسه و وضعیت سفارش",
            {
                "fields": (
                    "order_number",
                    "status_badge",
                    "created_at",
                    "updated_at",
                )
            },
        ),
        (
            "مشتری",
            {"fields": ("user", "customer_full_name", "customer_phone")},
        ),
        (
            "گیرنده و ارسال",
            {
                "fields": (
                    "recipient_name",
                    "recipient_phone",
                    "shipping_zone",
                    "shipping_address",
                    "postal_code",
                    "postal_tracking_code",
                )
            },
        ),
        (
            "جزئیات مالی",
            {
                "fields": (
                    "subtotal_amount",
                    "discount_amount",
                    "shipping_cost",
                    "total_amount",
                    "coupon",
                    "coupon_usage",
                )
            },
        ),
        (
            "پرداخت تاییدشده",
            {
                "fields": (
                    "payment_status_badge",
                    "payment_authority",
                    "payment_ref_id",
                    "payment_card_pan",
                    "payment_gateway_code",
                    "payment_fee",
                    "payment_verified_at",
                )
            },
        ),
        (
            "موجودی و نهایی‌سازی",
            {
                "fields": (
                    "stock_reduced",
                    "requires_manual_review",
                    "manual_review_reason",
                )
            },
        ),
    )

    def has_add_permission(self, request):
        return False

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is None or obj.status not in (
            Order.Status.PROCESSING,
            Order.Status.SHIPPED,
        ):
            return (*fields, "postal_tracking_code")
        return fields

    def get_object(self, request, object_id, from_field=None):
        obj = super().get_object(request, object_id, from_field)
        if obj is not None and request.method == "POST":
            # Django wraps changeform POST in atomic(); hold the Order lock
            # through form validation, save and standard admin history logging.
            return Order.objects.select_for_update().get(pk=obj.pk)
        return obj

    def save_model(self, request, obj, form, change):
        if change and "postal_tracking_code" in form.changed_data:
            updated = update_order_postal_tracking(obj.pk, obj.postal_tracking_code)
            obj.postal_tracking_code = updated.postal_tracking_code
        super().save_model(request, obj, form, change)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("user", "coupon")
            .prefetch_related(
                Prefetch(
                    "payments",
                    queryset=Payment.objects.order_by("-created_at"),
                    to_attr="_admin_payments",
                )
            )
        )

    @admin.display(description="شماره سفارش", ordering="id")
    def order_number(self, obj):
        return f"#{obj.pk}"

    @admin.display(description="نام مشتری", ordering="user__last_name")
    def customer_full_name(self, obj):
        return obj.user.get_full_name() or "—"

    @admin.display(description="تلفن مشتری", ordering="user__phone_number")
    def customer_phone(self, obj):
        return obj.user.phone_number

    @admin.display(description="مبلغ کل", ordering="total_amount")
    def formatted_total_amount(self, obj):
        return f"{obj.total_amount:,} تومان"

    @admin.display(description="محدوده ارسال", ordering="shipping_zone")
    def shipping_zone_label(self, obj):
        return obj.get_shipping_zone_display() if obj.shipping_zone else "ثبت نشده"

    @admin.display(description="هزینه ارسال", ordering="shipping_cost")
    def formatted_shipping_cost(self, obj):
        return f"{obj.shipping_cost:,} تومان"

    @admin.display(description="وضعیت سفارش", ordering="status")
    def status_badge(self, obj):
        labels = {
            Order.Status.PENDING: "در انتظار پرداخت",
            Order.Status.PAYMENT_FAILED: "پرداخت ناموفق",
            Order.Status.PAID: "پرداخت موفق، در انتظار تایید فروشگاه",
            Order.Status.PROCESSING: "تایید شده و در حال آماده‌سازی",
            Order.Status.SHIPPED: "ارسال شده",
            Order.Status.DELIVERED: "تحویل داده شده",
            Order.Status.CANCELLED: "لغو شده",
        }
        colors = {
            Order.Status.PENDING: ("#92400e", "#fef3c7"),
            Order.Status.PAYMENT_FAILED: ("#991b1b", "#fee2e2"),
            Order.Status.PAID: ("#1e40af", "#dbeafe"),
            Order.Status.PROCESSING: ("#5b21b6", "#ede9fe"),
            Order.Status.SHIPPED: ("#1e3a8a", "#dbeafe"),
            Order.Status.DELIVERED: ("#166534", "#dcfce7"),
            Order.Status.CANCELLED: ("#4b5563", "#e5e7eb"),
        }
        foreground, background = colors.get(obj.status, ("#374151", "#f3f4f6"))
        return self._badge(
            labels.get(obj.status, obj.get_status_display()), foreground, background
        )

    @admin.display(description="وضعیت پرداخت")
    def payment_status_badge(self, obj):
        payment = self._latest_payment(obj)
        if not payment:
            return self._badge("بدون پرداخت", "#4b5563", "#e5e7eb")
        labels = {
            Payment.Status.PENDING: "در انتظار پرداخت",
            Payment.Status.PAID: "پرداخت شده",
            Payment.Status.FAILED: "ناموفق",
            Payment.Status.CANCELLED: "لغو شده",
        }
        colors = {
            Payment.Status.PENDING: ("#92400e", "#fef3c7"),
            Payment.Status.PAID: ("#166534", "#dcfce7"),
            Payment.Status.FAILED: ("#991b1b", "#fee2e2"),
            Payment.Status.CANCELLED: ("#4b5563", "#e5e7eb"),
        }
        foreground, background = colors[payment.status]
        return self._badge(labels[payment.status], foreground, background)

    @admin.display(description="بررسی دستی", ordering="requires_manual_review")
    def manual_review_badge(self, obj):
        if obj.requires_manual_review:
            return self._badge("نیازمند بررسی فوری", "#9a3412", "#ffedd5")
        return self._badge("عادی", "#166534", "#dcfce7")

    @admin.display(description="وضعیت استفاده کوپن")
    def coupon_usage(self, obj):
        if obj.coupon is None:
            return "بدون کوپن"
        limit = (
            obj.coupon.usage_limit if obj.coupon.usage_limit is not None else "نامحدود"
        )
        return f"{obj.coupon.used_count} استفاده از {limit}"

    @admin.display(description="Authority")
    def payment_authority(self, obj):
        payment = self._latest_payment(obj)
        return payment.authority if payment and payment.authority else "—"

    @admin.display(description="شماره پیگیری")
    def payment_ref_id(self, obj):
        payment = self._latest_payment(obj)
        return payment.ref_id if payment and payment.ref_id else "—"

    @admin.display(description="شماره کارت")
    def payment_card_pan(self, obj):
        payment = self._latest_payment(obj)
        return mask_card_pan(payment.card_pan) if payment else "—"

    @admin.display(description="کد درگاه")
    def payment_gateway_code(self, obj):
        payment = self._latest_payment(obj)
        return (
            payment.gateway_code
            if payment and payment.gateway_code is not None
            else "—"
        )

    @admin.display(description="کارمزد")
    def payment_fee(self, obj):
        payment = self._latest_payment(obj)
        return payment.fee if payment and payment.fee is not None else "—"

    @admin.display(description="زمان تایید پرداخت")
    def payment_verified_at(self, obj):
        payment = self._latest_payment(obj)
        return payment.verified_at if payment else None

    @admin.action(description="تایید سفارش و شروع آماده‌سازی")
    def mark_as_processing(self, request, queryset):
        self._transition_orders(
            request,
            queryset,
            to_status=Order.Status.PROCESSING,
            success_message="{} سفارش تایید شد و وارد مرحله آماده‌سازی شد.",
        )

    @admin.action(description="تغییر وضعیت به ارسال شده")
    def mark_as_shipped(self, request, queryset):
        self._transition_orders(
            request,
            queryset,
            to_status=Order.Status.SHIPPED,
            success_message="{} سفارش به وضعیت ارسال شده تغییر کرد.",
        )

    @admin.action(description="تغییر وضعیت به تحویل داده شده")
    def mark_as_delivered(self, request, queryset):
        self._transition_orders(
            request,
            queryset,
            to_status=Order.Status.DELIVERED,
            success_message="{} سفارش به وضعیت تحویل داده شده تغییر کرد.",
        )

    @admin.action(description="لغو سفارش‌های انتخاب‌شده")
    def mark_as_cancelled(self, request, queryset):
        selected_ids = sorted(queryset.values_list("pk", flat=True))
        changed_orders = []
        for order_id in selected_ids:
            try:
                result = cancel_order(order_id)
            except OrderCancellationNotAllowed:
                continue
            if not result.cancelled:
                continue
            changed_orders.append(result.order)
            notify_order_status_after_commit(result.order, Order.Status.CANCELLED)
            self.log_change(
                request,
                result.order,
                "تغییر وضعیت سفارش به لغو شده",
            )

        changed_count = len(changed_orders)
        skipped_count = len(selected_ids) - changed_count
        if changed_count:
            self.message_user(
                request,
                f"{self._persian_number(changed_count)} سفارش لغو شد.",
                level=messages.SUCCESS,
            )
        if skipped_count:
            self.message_user(
                request,
                (
                    f"{self._persian_number(skipped_count)} سفارش به دلیل وضعیت "
                    "نامعتبر یا نیاز به بررسی دستی تغییر نکرد."
                ),
                level=messages.WARNING,
            )

    def _transition_orders(
        self,
        request,
        queryset,
        *,
        to_status,
        success_message,
    ):
        selected_ids = set(queryset.values_list("pk", flat=True))
        try:
            with transaction.atomic():
                changed_orders = transition_fulfillment_orders(
                    selected_ids, to_status=to_status
                )
                for order, old_status in changed_orders:
                    notify_order_status_after_commit(order, to_status)
                    self.log_change(
                        request,
                        order,
                        (
                            "تغییر وضعیت سفارش از "
                            f"{self._status_label(old_status)} به "
                            f"{self._status_label(to_status)}"
                        ),
                    )
        except ValidationError:
            self.message_user(
                request,
                "هیچ سفارشی تغییر نکرد. ابتدا کد رهگیری معتبر تمام سفارش‌های "
                "آماده ارسال را در صفحه هر سفارش ثبت کنید.",
                level=messages.ERROR,
            )
            return

        changed_count = len(changed_orders)
        skipped_count = len(selected_ids) - changed_count
        if changed_count:
            self.message_user(
                request,
                success_message.format(self._persian_number(changed_count)),
                level=messages.SUCCESS,
            )
        if skipped_count:
            self.message_user(
                request,
                (
                    f"{self._persian_number(skipped_count)} سفارش به دلیل وضعیت "
                    "نامعتبر یا نیاز به بررسی دستی تغییر نکرد."
                ),
                level=messages.WARNING,
            )

    def _latest_payment(self, obj):
        prefetched = getattr(obj, "_admin_payments", None)
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return obj.payments.order_by("-created_at").first()

    @staticmethod
    def _badge(label, foreground, background):
        return format_html(
            '<span style="display:inline-block;padding:4px 9px;border-radius:999px;'
            'font-weight:700;color:{};background:{};white-space:nowrap">{}</span>',
            foreground,
            background,
            label,
        )

    @staticmethod
    def _persian_number(value):
        return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))

    @staticmethod
    def _status_label(status):
        return {
            Order.Status.PENDING: "در انتظار پرداخت",
            Order.Status.PAYMENT_FAILED: "پرداخت ناموفق",
            Order.Status.PAID: "پرداخت موفق، در انتظار تایید فروشگاه",
            Order.Status.PROCESSING: "تایید شده و در حال آماده‌سازی",
            Order.Status.SHIPPED: "ارسال شده",
            Order.Status.DELIVERED: "تحویل داده شده",
            Order.Status.CANCELLED: "لغو شده",
        }[status]


@admin.register(OrderItem)
class OrderItemAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "order",
        "product_name",
        "product_price",
        "quantity",
        "line_total",
    )
    search_fields = ("order__id", "product_name", "product__sku")
    list_filter = ("order__status",)
    list_select_related = ("order", "product")
    readonly_fields = (
        "order",
        "product",
        "product_name",
        "product_price",
        "quantity",
        "line_total",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
