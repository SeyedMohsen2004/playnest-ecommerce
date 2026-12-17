from django import forms
from django.contrib import admin
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone

from orders.models import Order
from orders.services import lock_order_and_payments_for_payment
from payments.models import Payment, PaymentSettings


class PaymentResolutionForm(forms.Form):
    reason = forms.CharField(max_length=500, label="Resolution reason")
    evidence = forms.CharField(max_length=1000, label="Provider evidence/reference")


@admin.register(PaymentSettings)
class PaymentSettingsAdmin(admin.ModelAdmin):
    fields = ("online_discount_percentage", "updated_at")
    readonly_fields = ("updated_at",)
    list_display = ("online_discount_percentage", "updated_at")

    def has_add_permission(self, request):
        return not PaymentSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        from django.http import HttpResponseRedirect
        from django.urls import reverse

        if not self.has_view_or_change_permission(request):
            return super().changelist_view(request, extra_context=extra_context)
        settings_obj = PaymentSettings.load()
        return HttpResponseRedirect(
            reverse("admin:payments_paymentsettings_change", args=(settings_obj.pk,))
        )


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    change_form_template = "admin/payments/payment/change_form.html"
    list_display = (
        "id",
        "customer_phone",
        "order",
        "gateway",
        "amount",
        "status",
        "attempt_lifecycle",
        "request_stage",
        "provider_operation_stage",
        "manual_review_required",
        "last_reconciliation_outcome",
        "last_reconciled_at",
        "status_from_gateway",
        "gateway_code",
        "authority",
        "ref_id",
        "created_at",
        "verified_at",
    )
    search_fields = (
        "authority",
        "status_from_gateway",
        "ref_id",
        "user__phone_number",
        "user__email",
        "order__id",
    )
    list_filter = (
        "gateway",
        "status",
        "attempt_lifecycle",
        "request_stage",
        "provider_operation_stage",
        "gateway_code",
        "created_at",
        "verified_at",
    )
    list_select_related = ("order", "user")
    readonly_fields = (
        "user",
        "order",
        "gateway",
        "amount",
        "subtotal_amount",
        "coupon_discount_amount",
        "online_discount_percentage",
        "online_discount_amount",
        "shipping_amount",
        "status",
        "attempt_lifecycle",
        "request_stage",
        "provider_operation_stage",
        "authority",
        "transaction_id",
        "provider_transaction_id",
        "status_from_gateway",
        "gateway_code",
        "gateway_message",
        "ref_id",
        "card_pan",
        "card_hash",
        "fee",
        "fee_type",
        "gateway_response",
        "cart_finalized",
        "created_at",
        "updated_at",
        "paid_at",
        "verified_at",
        "manual_review_required",
        "last_reconciliation_outcome",
        "last_reconciled_at",
        "manual_resolution_reason",
        "manual_resolution_evidence",
        "manual_resolved_by",
        "manual_resolved_at",
    )
    actions = ()
    exclude = ("gateway_token", "payment_page_url")
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    autocomplete_fields = ("user", "order")
    fieldsets = (
        (
            "Payment",
            {
                "fields": (
                    "user",
                    "order",
                    "gateway",
                    "amount",
                    "status",
                    "attempt_lifecycle",
                    "request_stage",
                    "provider_operation_stage",
                    "manual_review_required",
                    "last_reconciliation_outcome",
                    "last_reconciled_at",
                )
            },
        ),
        (
            "Financial snapshot",
            {
                "fields": (
                    "subtotal_amount",
                    "coupon_discount_amount",
                    "online_discount_percentage",
                    "online_discount_amount",
                    "shipping_amount",
                )
            },
        ),
        (
            "Gateway tracking",
            {
                "fields": (
                    "authority",
                    "transaction_id",
                    "provider_transaction_id",
                    "status_from_gateway",
                    "gateway_code",
                    "gateway_message",
                    "ref_id",
                    "card_pan",
                    "fee",
                    "fee_type",
                    "gateway_response",
                    "cart_finalized",
                )
            },
        ),
        (
            "Manual resolution audit",
            {
                "fields": (
                    "manual_resolution_reason",
                    "manual_resolution_evidence",
                    "manual_resolved_by",
                    "manual_resolved_at",
                )
            },
        ),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at", "paid_at", "verified_at")},
        ),
    )

    def has_add_permission(self, request):
        return False

    def get_urls(self):
        custom_urls = [
            path(
                "<int:object_id>/resolve-uncertain/",
                self.admin_site.admin_view(self.resolve_uncertain_view),
                name="payments_payment_resolve_uncertain",
            )
        ]
        return custom_urls + super().get_urls()

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = extra_context or {}
        payment = self.get_object(request, object_id)
        if (
            payment is not None
            and payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN
            and payment.status != Payment.Status.PAID
            and payment.verified_at is None
            and self.has_change_permission(request, payment)
        ):
            extra_context["resolve_uncertain_url"] = reverse(
                "admin:payments_payment_resolve_uncertain", args=(payment.pk,)
            )
        return super().change_view(
            request, object_id, form_url, extra_context=extra_context
        )

    def resolve_uncertain_view(self, request, object_id):
        payment = get_object_or_404(Payment, pk=object_id)
        if not self.has_change_permission(request, payment):
            return HttpResponseForbidden()
        form = PaymentResolutionForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            try:
                with transaction.atomic():
                    order, payments, locked_payment = (
                        lock_order_and_payments_for_payment(payment.pk)
                    )
                    if (
                        locked_payment.attempt_lifecycle
                        != Payment.AttemptLifecycle.UNCERTAIN
                        or locked_payment.status == Payment.Status.PAID
                        or locked_payment.verified_at is not None
                    ):
                        raise ValidationError(
                            "Only an unverified uncertain attempt can be resolved here."
                        )
                    if (
                        locked_payment.provider_operation_token is not None
                        and locked_payment.provider_operation_lease_until is not None
                        and locked_payment.provider_operation_lease_until
                        > timezone.now()
                    ):
                        raise ValidationError(
                            (
                                "Provider reconciliation is active. "
                                "Wait for it to finish before "
                                "resolving this attempt."
                            )
                        )
                    if locked_payment.provider_operation_stage in {
                        "verify_sent",
                        "settlement_sent",
                        "revert_sent",
                    }:
                        raise ValidationError(
                            (
                                "A provider operation may have completed. Reconcile "
                                "authoritative provider status "
                                "before resolving this attempt."
                            )
                        )
                    reason = form.cleaned_data["reason"].strip()
                    evidence = form.cleaned_data["evidence"].strip()
                    if not reason or not evidence:
                        raise ValidationError(
                            "Reason and provider evidence are required."
                        )
                    locked_payment.attempt_lifecycle = Payment.AttemptLifecycle.TERMINAL
                    if locked_payment.status == Payment.Status.PENDING:
                        locked_payment.status = Payment.Status.FAILED
                    locked_payment.manual_review_required = False
                    # The row lock serializes this close with new claims. An
                    # expired owner is fenced from subsequent local writes.
                    locked_payment.provider_operation_token = None
                    locked_payment.provider_operation_lease_until = None
                    locked_payment.manual_resolution_reason = reason
                    locked_payment.manual_resolution_evidence = evidence
                    locked_payment.manual_resolved_by = request.user
                    locked_payment.manual_resolved_at = timezone.now()
                    locked_payment.last_reconciliation_outcome = (
                        "manual_terminal_resolution"
                    )
                    locked_payment.save(
                        update_fields=(
                            "attempt_lifecycle",
                            "status",
                            "manual_review_required",
                            "provider_operation_token",
                            "provider_operation_lease_until",
                            "manual_resolution_reason",
                            "manual_resolution_evidence",
                            "manual_resolved_by",
                            "manual_resolved_at",
                            "last_reconciliation_outcome",
                            "updated_at",
                        )
                    )
                    if order.status in (
                        Order.Status.PENDING,
                        Order.Status.PAYMENT_FAILED,
                    ) and not any(
                        item.pk != locked_payment.pk
                        and item.status == Payment.Status.PAID
                        for item in payments
                    ):
                        order.status = Order.Status.PAYMENT_FAILED
                        order.save(update_fields=("status", "updated_at"))
                self.log_change(
                    request,
                    locked_payment,
                    (
                        "Manually resolved uncertain payment using recorded "
                        "provider evidence."
                    ),
                )
                self.message_user(
                    request, "Payment attempt recorded as terminal.", messages.SUCCESS
                )
                return redirect(
                    reverse("admin:payments_payment_change", args=(payment.pk,))
                )
            except ValidationError as exc:
                form.add_error(None, exc.messages[0])
        context = {
            **self.admin_site.each_context(request),
            "title": "Resolve uncertain payment attempt",
            "opts": self.model._meta,
            "original": payment,
            "form": form,
            "cancel_url": reverse("admin:payments_payment_change", args=(payment.pk,)),
        }
        return TemplateResponse(
            request,
            "admin/payments/payment/resolve_uncertain.html",
            context,
        )

    @admin.display(description="Customer phone", ordering="user__phone_number")
    def customer_phone(self, obj):
        return obj.user.phone_number
