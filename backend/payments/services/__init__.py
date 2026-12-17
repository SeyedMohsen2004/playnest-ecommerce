import logging
import uuid
from collections import Counter
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from datetime import timedelta

from orders.models import CouponRedemption, Order
from orders.services import (
    CouponCapacityUnavailable,
    CouponRedemptionInconsistent,
    InventoryUnavailable,
    ensure_coupon_capacity_for_reservation,
    ensure_coupon_capacity_for_user,
    finalize_locked_order_inventory,
    lock_cart_items,
    lock_coupon_redemption,
    lock_order_and_payments,
    lock_order_and_payments_for_payment,
    lock_user_cart,
    notify_order_status_after_commit,
)
from payments.models import Payment
from payments.pricing import calculate_payment_quote
from payments.services.zarinpal import (
    PaymentVerificationResult,
    ZarinPalError,
    ZarinPalService,
)
from payments.services.torobpay import TorobPayError, TorobPayService
from products.models import Product

logger = logging.getLogger(__name__)

INVENTORY_REVIEW_REASON = (
    "Verified payment completed, but inventory was insufficient during " "finalization."
)
CANCELLED_ORDER_REVIEW_REASON = (
    "Verified payment was received for an order that was already cancelled."
)
INCONSISTENT_ORDER_REVIEW_REASON = (
    "Verified payment requires manual review because the order was already in "
    "fulfillment without completed inventory finalization."
)
COUPON_REVIEW_REASON = (
    "Verified payment completed, but its coupon capacity was no longer safely "
    "available during finalization."
)
COUPON_REDEMPTION_REVIEW_REASON = (
    "Verified payment completed, but its coupon reservation was inconsistent."
)
LOCAL_CONSTRAINT_REVIEW_REASON = (
    "Verified payment completed, but a local finalization constraint failed."
)
LOCAL_VALIDATION_REVIEW_REASON = (
    "Verified payment completed, but local finalization validation failed."
)
MULTIPLE_PAID_PAYMENTS_REVIEW_REASON = (
    "More than one payment attempt for this order has verified as paid."
)
LATE_SUCCESS_CONFLICT_REVIEW_REASON = (
    "A terminal failed attempt later returned authoritative success evidence."
)
VERIFICATION_CONFLICT_REVIEW_REASON = (
    "A repeated gateway verification returned data that conflicts with the "
    "already stored verified payment."
)

RECOVERABLE_REVIEW_REASONS = frozenset(
    {
        INVENTORY_REVIEW_REASON,
        COUPON_REVIEW_REASON,
    }
)
REVIEW_REASON_PRIORITY = {
    INVENTORY_REVIEW_REASON: 10,
    COUPON_REVIEW_REASON: 10,
    LOCAL_VALIDATION_REVIEW_REASON: 30,
    LOCAL_CONSTRAINT_REVIEW_REASON: 40,
    COUPON_REDEMPTION_REVIEW_REASON: 50,
    INCONSISTENT_ORDER_REVIEW_REASON: 60,
    CANCELLED_ORDER_REVIEW_REASON: 70,
    MULTIPLE_PAID_PAYMENTS_REVIEW_REASON: 80,
    VERIFICATION_CONFLICT_REVIEW_REASON: 90,
    LATE_SUCCESS_CONFLICT_REVIEW_REASON: 100,
}


class PaymentStockUnavailable(Exception):
    def __init__(self, items):
        self.items = items
        super().__init__("Order stock is unavailable.")


@dataclass(frozen=True)
class PaymentFinalizationResult:
    payment_id: int
    order_id: int
    order_paid: bool
    requires_manual_review: bool
    reason: str = ""


@transaction.atomic
def prepare_payment_attempt(order_id, gateway=Payment.Gateway.ZARINPAL):
    """Create or reuse the order's sole open or uncertain payment attempt."""
    order, payments = lock_order_and_payments(order_id)
    if order.status not in (Order.Status.PENDING, Order.Status.PAYMENT_FAILED):
        raise ValidationError("این سفارش در وضعیت قابل پرداخت نیست.")

    coupon, redemption = lock_coupon_redemption(order)
    if coupon is not None:
        if redemption is None:
            ensure_coupon_capacity_for_reservation(coupon)
            ensure_coupon_capacity_for_user(coupon, order.user_id)
            redemption = CouponRedemption.objects.create(
                coupon=coupon,
                order=order,
                state=CouponRedemption.State.RESERVED,
            )
        elif redemption.state != CouponRedemption.State.RESERVED:
            raise CouponCapacityUnavailable(
                {"coupon": "Coupon reservation is no longer available."}
            )

    order_items = list(order.items.order_by("pk"))
    product_ids = sorted({item.product_id for item in order_items})
    products = {
        product.pk: product
        for product in Product.objects.select_for_update()
        .filter(pk__in=product_ids)
        .order_by("pk")
    }
    stock_errors = []
    for item in order_items:
        product = products.get(item.product_id)
        if product is None or not product.is_active or product.stock < item.quantity:
            stock_errors.append(
                {
                    "product_name": item.product_name,
                    "requested_quantity": item.quantity,
                    "available_stock": (
                        product.stock if product and product.is_active else 0
                    ),
                }
            )
    if stock_errors:
        raise PaymentStockUnavailable(stock_errors)

    payment = next(
        (
            candidate
            for candidate in payments
            if candidate.attempt_lifecycle
            in (Payment.AttemptLifecycle.OPEN, Payment.AttemptLifecycle.UNCERTAIN)
        ),
        None,
    )
    if payment is not None and payment.gateway != gateway:
        raise ValidationError(
            "یک تلاش پرداخت در حال انجام است؛ تا تعیین تکلیف آن امکان تغییر درگاه نیست."
        )
    if payment is None:
        quote = calculate_payment_quote(order, gateway, for_update=True)
        payment = Payment.objects.create(
            user=order.user,
            order=order,
            gateway=gateway,
            amount=quote.total_amount,
            subtotal_amount=quote.subtotal_amount,
            coupon_discount_amount=quote.coupon_discount_amount,
            online_discount_percentage=quote.online_discount_percentage,
            online_discount_amount=quote.online_discount_amount,
            shipping_amount=quote.shipping_amount,
            transaction_id=str(uuid.uuid4()),
        )
    return payment


def request_payment(payment):
    """Initiate once; an ambiguous create request is never automatically retried."""
    payment = Payment.objects.select_related("order", "order__user").get(pk=payment.pk)
    if payment.status != Payment.Status.PENDING:
        raise ValidationError("Only pending payments can be requested.")
    if payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN:
        return payment
    if payment.authority or payment.gateway_token:
        return payment
    if payment.request_stage == Payment.RequestStage.CREATE_REQUEST_SENT or (
        payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN
    ):
        return payment

    if (
        payment.gateway == Payment.Gateway.ZARINPAL
        and not settings.ZARINPAL_MERCHANT_ID
    ):
        raise ValidationError("ZarinPal is not configured.")

    with transaction.atomic():
        order, _payments, locked_payment = lock_order_and_payments_for_payment(
            payment.pk
        )
        if locked_payment.authority or locked_payment.gateway_token:
            return locked_payment
        if (
            locked_payment.request_stage == Payment.RequestStage.CREATE_REQUEST_SENT
            or (locked_payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN)
        ):
            return locked_payment
        if locked_payment.status != Payment.Status.PENDING:
            raise ValidationError("Only pending payments can be requested.")
        if locked_payment.gateway == Payment.Gateway.TOROBPAY:
            locked_payment.request_stage = Payment.RequestStage.ELIGIBILITY_CHECK
            locked_payment.status_from_gateway = "eligibility_check"
        else:
            # Persist the uncertainty barrier before the external POST. A crash
            # from this point on must not result in another payable authority.
            locked_payment.request_stage = Payment.RequestStage.CREATE_REQUEST_SENT
            locked_payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
            locked_payment.manual_review_required = True
            locked_payment.status_from_gateway = "requesting"
        locked_payment.save(
            update_fields=(
                "request_stage",
                "attempt_lifecycle",
                "manual_review_required",
                "status_from_gateway",
                "updated_at",
            )
        )
        payment = locked_payment

    try:
        if payment.gateway == Payment.Gateway.ZARINPAL:
            result = ZarinPalService().create_payment(
                payment.order, amount=payment.amount
            )
            gateway_token = ""
            authority = result.authority
            payment_url_value = result.payment_url
            code, message, response = (
                result.code,
                result.message,
                result.gateway_response,
            )
        elif payment.gateway == Payment.Gateway.TOROBPAY:
            torob = TorobPayService()
            amount_rial = toman_to_rial(payment.amount)
            eligibility = torob.eligible(amount_rial)
            if not eligibility["eligible"]:
                _finish_precreation_rejection(payment.pk, "eligibility_rejected")
                raise ValidationError(
                    "خرید اعتباری ترب‌پی برای این مبلغ در دسترس نیست."
                )
            payload = build_torobpay_payload(payment)
            with transaction.atomic():
                order, _payments, locked_payment = lock_order_and_payments_for_payment(
                    payment.pk
                )
                if (
                    locked_payment.status != Payment.Status.PENDING
                    or order.status
                    not in (
                        Order.Status.PENDING,
                        Order.Status.PAYMENT_FAILED,
                    )
                ):
                    raise ValidationError("Only pending payments can be requested.")
                if (
                    locked_payment.request_stage
                    != Payment.RequestStage.ELIGIBILITY_CHECK
                ):
                    return locked_payment
                locked_payment.request_stage = Payment.RequestStage.CREATE_REQUEST_SENT
                locked_payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
                locked_payment.manual_review_required = True
                locked_payment.status_from_gateway = "requesting"
                locked_payment.save(
                    update_fields=(
                        "request_stage",
                        "attempt_lifecycle",
                        "manual_review_required",
                        "status_from_gateway",
                        "updated_at",
                    )
                )
                payment = locked_payment
            result = torob.create_payment(payload)
            gateway_token = result.payment_token
            authority = None
            payment_url_value = result.payment_page_url
            code, message, response = 200, "TorobPay token created", {}
        else:
            raise ValidationError("درگاه پرداخت معتبر نیست.")
    except ZarinPalError:
        _mark_request_uncertain(
            payment.pk, message="ZarinPal create outcome is unresolved."
        )
        return Payment.objects.get(pk=payment.pk)
    except TorobPayError as exc:
        _mark_request_uncertain(
            payment.pk, message="TorobPay create outcome is unresolved."
        )
        payment.refresh_from_db()
        if payment.request_stage == Payment.RequestStage.CREATE_REQUEST_SENT:
            return payment
        raise ValidationError("آماده‌سازی پرداخت ترب‌پی انجام نشد.") from exc
    except Exception:
        # Do not clear the barrier after an arbitrary exception: provider POST
        # processing may have succeeded before the response was lost.
        _mark_request_uncertain(
            payment.pk, message="Payment creation outcome is unresolved."
        )
        raise

    with transaction.atomic():
        order, _payments, locked_payment = lock_order_and_payments_for_payment(
            payment.pk
        )
        if locked_payment.authority or locked_payment.gateway_token:
            return locked_payment
        if locked_payment.request_stage != Payment.RequestStage.CREATE_REQUEST_SENT:
            return locked_payment
        if locked_payment.attempt_lifecycle == Payment.AttemptLifecycle.TERMINAL:
            return locked_payment
        locked_payment.authority = authority
        locked_payment.gateway_token = gateway_token
        locked_payment.payment_page_url = payment_url_value
        locked_payment.request_stage = Payment.RequestStage.AUTHORITY_OR_TOKEN_RECEIVED
        # A local cancellation during the provider call cannot invalidate the
        # authority/token. Keep it blocking and reconcilable in that case.
        if locked_payment.status == Payment.Status.PENDING and order.status in (
            Order.Status.PENDING,
            Order.Status.PAYMENT_FAILED,
        ):
            locked_payment.attempt_lifecycle = Payment.AttemptLifecycle.OPEN
            locked_payment.manual_review_required = False
            locked_payment.status_from_gateway = ""
        else:
            locked_payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
            locked_payment.manual_review_required = True
        locked_payment.gateway_code = code
        locked_payment.gateway_message = message[:255]
        locked_payment.gateway_response = response
        locked_payment.save(
            update_fields=(
                "authority",
                "gateway_token",
                "payment_page_url",
                "status_from_gateway",
                "request_stage",
                "attempt_lifecycle",
                "manual_review_required",
                "gateway_code",
                "gateway_message",
                "gateway_response",
                "updated_at",
            )
        )
        locked_payment._payment_url = payment_url_value
        return locked_payment


def payment_url(payment):
    if payment.gateway == Payment.Gateway.TOROBPAY:
        if not payment.payment_page_url:
            return None
        return TorobPayService.validate_payment_url(payment.payment_page_url)
    return ZarinPalService().payment_url(payment.authority)


@transaction.atomic
def _mark_request_uncertain(payment_id, *, message):
    _order, _payments, payment = lock_order_and_payments_for_payment(payment_id)
    if (
        payment.status == Payment.Status.PENDING
        and payment.request_stage == Payment.RequestStage.CREATE_REQUEST_SENT
        and payment.attempt_lifecycle != Payment.AttemptLifecycle.TERMINAL
    ):
        payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
        payment.gateway_message = message[:255]
        payment.save(
            update_fields=("attempt_lifecycle", "gateway_message", "updated_at")
        )


@transaction.atomic
def _finish_precreation_rejection(payment_id, reason):
    order, _payments, payment = lock_order_and_payments_for_payment(payment_id)
    if payment.status == Payment.Status.PENDING:
        payment.status = Payment.Status.FAILED
        payment.attempt_lifecycle = Payment.AttemptLifecycle.TERMINAL
        payment.status_from_gateway = reason[:50]
        payment.last_reconciliation_outcome = reason[:64]
        payment.save(
            update_fields=(
                "status",
                "attempt_lifecycle",
                "status_from_gateway",
                "last_reconciliation_outcome",
                "updated_at",
            )
        )
        if order.status in (Order.Status.PENDING, Order.Status.PAYMENT_FAILED):
            order.status = Order.Status.PAYMENT_FAILED
            order.save(update_fields=("status", "updated_at"))


@transaction.atomic
def _record_reconciliation_observation(payment_id, provider_state, ownership_token):
    _order, _payments, payment = lock_order_and_payments_for_payment(payment_id)
    if not _has_provider_operation_ownership(payment, ownership_token):
        return None
    payment.last_reconciled_at = timezone.now()
    payment.last_reconciliation_outcome = str(provider_state)[:64]
    payment.save(
        update_fields=(
            "last_reconciled_at",
            "last_reconciliation_outcome",
            "updated_at",
        )
    )
    return payment


@transaction.atomic
def _claim_provider_operation(payment_id):
    """Claim reconciliation in a short transaction; provider I/O runs unlocked."""
    _order, _payments, payment = lock_order_and_payments_for_payment(payment_id)
    now = timezone.now()
    reconcilable = payment.status == Payment.Status.PENDING or (
        payment.status == Payment.Status.FAILED
        and payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN
    )
    if (
        payment.gateway != Payment.Gateway.TOROBPAY
        or not reconcilable
        or payment.attempt_lifecycle == Payment.AttemptLifecycle.TERMINAL
    ):
        return None
    if (
        payment.provider_operation_lease_until
        and payment.provider_operation_lease_until > now
    ):
        return None
    token = uuid.uuid4()
    payment.provider_operation_token = token
    # This is deliberately longer than the expected sequence of bounded calls.
    # Provider operation stages below prevent replay after an ambiguous timeout.
    payment.provider_operation_lease_until = now + timedelta(minutes=5)
    payment.save(
        update_fields=(
            "provider_operation_token",
            "provider_operation_lease_until",
            "updated_at",
        )
    )
    return token


@transaction.atomic
def _release_provider_operation(payment_id, token):
    _order, _payments, payment = lock_order_and_payments_for_payment(payment_id)
    if payment.provider_operation_token != token:
        return False
    payment.provider_operation_token = None
    payment.provider_operation_lease_until = None
    payment.save(
        update_fields=(
            "provider_operation_token",
            "provider_operation_lease_until",
            "updated_at",
        )
    )
    return True


def _has_provider_operation_ownership(payment, token):
    return bool(
        token
        and payment.provider_operation_token == token
        and payment.provider_operation_lease_until
        and payment.provider_operation_lease_until > timezone.now()
        and (
            payment.status == Payment.Status.PENDING
            or (
                payment.status == Payment.Status.FAILED
                and payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN
            )
        )
        and payment.attempt_lifecycle
        in (Payment.AttemptLifecycle.OPEN, Payment.AttemptLifecycle.UNCERTAIN)
    )


@transaction.atomic
def _set_provider_operation_stage(payment_id, ownership_token, stage):
    _order, _payments, payment = lock_order_and_payments_for_payment(payment_id)
    if not _has_provider_operation_ownership(payment, ownership_token):
        return False
    payment.provider_operation_stage = stage
    payment.save(update_fields=("provider_operation_stage", "updated_at"))
    return True


@transaction.atomic
def _record_provider_verify_success(payment_id, ownership_token, transaction_id):
    """Persist Verify evidence before attempting the distinct Settlement step."""
    _order, _payments, payment = lock_order_and_payments_for_payment(payment_id)
    if not _has_provider_operation_ownership(payment, ownership_token):
        return False
    transaction_id = str(transaction_id or "").strip()
    if not transaction_id:
        return False
    if (
        payment.provider_transaction_id
        and payment.provider_transaction_id != transaction_id
    ):
        raise ValidationError("TorobPay Verify transaction reference did not match.")
    payment.provider_transaction_id = transaction_id
    payment.verified_at = payment.verified_at or timezone.now()
    payment.provider_operation_stage = "settlement_sent"
    payment.last_reconciliation_outcome = "verify_confirmed"
    payment.last_reconciled_at = timezone.now()
    payment.save(
        update_fields=(
            "provider_transaction_id",
            "verified_at",
            "provider_operation_stage",
            "last_reconciliation_outcome",
            "last_reconciled_at",
            "updated_at",
        )
    )
    return True


def toman_to_rial(amount):
    return int(amount) * 10


def build_torobpay_payload(payment):
    order = payment.order
    if not order.shipping_city or not order.shipping_province:
        raise ValidationError("شهر و استان سفارش برای خرید اعتباری الزامی است.")
    items = list(order.items.select_related("product__category").order_by("pk"))
    cart_items = []
    for item in items:
        category = getattr(getattr(item.product, "category", None), "name", "")
        if not category:
            raise ValidationError(
                "دسته‌بندی یکی از کالاها برای پرداخت ترب‌پی موجود نیست."
            )
        cart_items.append(
            {
                "id": str(item.product_id),
                "name": item.product_name,
                "count": item.quantity,
                # The provider carries quantity separately; amount is the
                # snapshot unit price, while count * amount yields line total.
                "amount": toman_to_rial(item.product_price),
                "category": category,
                "commissionType": 0,
            }
        )
    if not cart_items:
        raise ValidationError("سبد سفارش برای پرداخت خالی است.")
    if sum(item.line_total for item in items) != payment.subtotal_amount:
        raise ValidationError("مبلغ اقلام سفارش با تصویر مالی پرداخت همخوانی ندارد.")
    order_total = toman_to_rial(payment.subtotal_amount + payment.shipping_amount)
    return {
        "amount": toman_to_rial(payment.amount),
        "discountAmount": toman_to_rial(payment.coupon_discount_amount),
        "paymentMethodTypeDto": "ONLINE_CREDIT",
        "returnURL": settings.TOROBPAY_RETURN_URL,
        "transactionId": payment.transaction_id,
        "cartList": [
            {
                "cartId": str(order.pk),
                "totalAmount": order_total,
                "taxAmount": 0,
                "shippingAmount": toman_to_rial(payment.shipping_amount),
                "isTaxIncluded": False,
                "isShipmentIncluded": True,
                "cartItems": cart_items,
            }
        ],
        "address": order.shipping_address,
        "postalCode": order.postal_code,
        "customer_full_name": order.recipient_name,
        "city": order.shipping_city,
        "province": order.shipping_province,
        "registration_phone_number": order.user.phone_number,
        "mobile": order.recipient_phone,
    }


def reconcile_torobpay_payment(payment_id, *, torob_service=None, allow_verify=False):
    """Use TorobPay status as the source of truth, then verify/settle in order."""
    token = _claim_provider_operation(payment_id)
    if token is None:
        return None
    try:
        return _reconcile_torobpay_claimed(
            payment_id, token, torob_service=torob_service, allow_verify=allow_verify
        )
    except (TorobPayError, ValidationError):
        _record_provider_uncertainty(
            payment_id,
            token,
            "TorobPay reconciliation outcome remains unresolved.",
        )
        raise
    finally:
        _release_provider_operation(payment_id, token)


def _reconcile_torobpay_claimed(
    payment_id, token, *, torob_service=None, allow_verify=False
):
    payment = Payment.objects.select_related("order").get(pk=payment_id)
    if payment.gateway != Payment.Gateway.TOROBPAY or not payment.gateway_token:
        raise ValidationError("TorobPay payment token is unavailable.")
    if payment.attempt_lifecycle == Payment.AttemptLifecycle.TERMINAL:
        return None

    torob = torob_service or TorobPayService()
    allow_verify = allow_verify or payment.status_from_gateway == "OK"
    provider_status = _validated_torob_status(torob, payment)
    latest_payment = _record_reconciliation_observation(
        payment.pk, provider_status.status, token
    )
    if latest_payment is None:
        return None
    if provider_status.status == "REVERT":
        if payment.verified_at is not None:
            _record_provider_uncertainty(
                payment.pk,
                token,
                "TorobPay Status conflicts with previously confirmed Verify evidence.",
                callback_status="REVERT",
            )
            return None
        record_failed_callback(
            payment.pk, callback_status="REVERT", ownership_token=token
        )
        return None

    stage = payment.provider_operation_stage
    if stage == "verify_sent" and provider_status.status == "PENDING":
        _record_provider_uncertainty(
            payment.pk,
            token,
            "Verify outcome remains unresolved; Verify was not retried.",
        )
        return None
    if stage == "settlement_sent" and provider_status.status != "SETTLE":
        _record_provider_uncertainty(
            payment.pk,
            token,
            "Settlement outcome remains unresolved; Settlement was not retried.",
        )
        return None
    if stage == "revert_sent" and provider_status.status == "PENDING":
        _record_provider_uncertainty(
            payment.pk,
            token,
            "Revert outcome remains unresolved; Revert was not retried.",
        )
        return None

    if provider_status.status == "PENDING":
        # PENDING conflates NEW, IPG, and W_FOR_VERIFY in the documented API.
        # Only a successful browser return explicitly instructs Verify; a
        # background status lookup alone cannot distinguish the provider state.
        if not allow_verify:
            _record_provider_uncertainty(
                payment.pk,
                token,
                "TorobPay remains in a pending provider state.",
                callback_status="PENDING",
            )
            return None
        if not _set_provider_operation_stage(payment.pk, token, "verify_sent"):
            return None
        verified = torob.verify(payment.gateway_token)
        if not _has_matching_transaction_reference(
            verified.transaction_id, provider_status.transaction_id
        ):
            raise ValidationError(
                "TorobPay Verify transaction reference did not match."
            )
        if not _record_provider_verify_success(
            payment.pk, token, provider_status.transaction_id
        ):
            return None
        settled = torob.settle(payment.gateway_token)
        provider_transaction_id = provider_status.transaction_id
        if not _has_matching_transaction_reference(
            settled.transaction_id, provider_transaction_id
        ):
            raise ValidationError("TorobPay transaction reference did not match.")
    elif provider_status.status == "VERIFY":
        provider_transaction_id = provider_status.transaction_id
        if not _record_provider_verify_success(
            payment.pk, token, provider_transaction_id
        ):
            return None
        settled = torob.settle(payment.gateway_token)
        if not _has_matching_transaction_reference(
            settled.transaction_id, provider_transaction_id
        ):
            raise ValidationError("TorobPay transaction reference did not match.")
    elif provider_status.status == "SETTLE":
        provider_transaction_id = provider_status.transaction_id
    else:
        return None

    if provider_status.status != "SETTLE" and provider_transaction_id:
        # A successful operation response alone does not close the lifecycle;
        # Status must independently confirm the settled state, amount and ref.
        settled_status = _validated_torob_status(
            torob, payment, expected_transaction_id=provider_transaction_id
        )
        latest_payment = _record_reconciliation_observation(
            payment.pk, settled_status.status, token
        )
        if latest_payment is None:
            return None
        if settled_status.status != "SETTLE":
            _record_provider_uncertainty(
                payment.pk,
                token,
                "TorobPay Settlement is not yet confirmed by Status.",
                callback_status=settled_status.status,
            )
            return None
        provider_transaction_id = settled_status.transaction_id

    verification = PaymentVerificationResult(
        code=100,
        message="TorobPay payment verified and settled",
        ref_id=provider_transaction_id,
        card_pan=None,
        card_hash="",
        fee=None,
        fee_type="",
        gateway_response={"provider_status": "SETTLE"},
    )
    with transaction.atomic():
        _order, _payments, locked_payment = lock_order_and_payments_for_payment(
            payment.pk
        )
        if not _has_provider_operation_ownership(locked_payment, token):
            return None
        return finalize_verified_payment(
            payment.pk,
            authority=payment.transaction_id,
            verification=verification,
            provider_operation_token=token,
        )


def _validated_torob_status(torob, payment, *, expected_transaction_id=""):
    result = torob.status(payment.gateway_token)
    if result.amount != toman_to_rial(payment.amount):
        raise ValidationError("TorobPay reported an unexpected payment amount.")
    transaction_id = str(result.transaction_id or "").strip()
    expected = (
        expected_transaction_id
        or payment.provider_transaction_id
        or payment.ref_id
        or ""
    ).strip()
    if not transaction_id or (expected and transaction_id != expected):
        raise ValidationError("TorobPay transaction reference did not match.")
    return result


def _has_matching_transaction_reference(actual, expected):
    return (
        bool(str(actual or "").strip()) and str(actual).strip() == str(expected).strip()
    )


def _record_provider_uncertainty(payment_id, token, message, *, callback_status="OK"):
    return record_verification_uncertainty(
        payment_id,
        callback_status=callback_status,
        gateway_message=message,
        ownership_token=token,
    )


def revert_torobpay_payment(payment_id, *, torob_service=None):
    """Revert a failed callback only when TorobPay confirms that outcome."""
    token = _claim_provider_operation(payment_id)
    if token is None:
        return "UNRESOLVED", None
    try:
        return _revert_torobpay_claimed(payment_id, token, torob_service=torob_service)
    except (TorobPayError, ValidationError):
        _record_provider_uncertainty(
            payment_id,
            token,
            "TorobPay Revert outcome remains unresolved.",
            callback_status="FAILED",
        )
        raise
    finally:
        _release_provider_operation(payment_id, token)


def _revert_torobpay_claimed(payment_id, token, *, torob_service=None):
    payment = Payment.objects.select_related("order").get(pk=payment_id)
    if payment.gateway != Payment.Gateway.TOROBPAY or not payment.gateway_token:
        raise ValidationError("TorobPay payment token is unavailable.")
    if payment.status == Payment.Status.PAID:
        return "PAID", None
    if (
        payment.status == Payment.Status.FAILED
        and payment.attempt_lifecycle == Payment.AttemptLifecycle.TERMINAL
    ):
        return "REVERT", None

    torob = torob_service or TorobPayService()
    if payment.verified_at is not None or payment.provider_operation_stage in {
        "verify_sent",
        "settlement_sent",
        "settlement_confirmed",
    }:
        result = _reconcile_torobpay_claimed(payment.pk, token, torob_service=torob)
        return ("SETTLE", result) if result is not None else ("UNRESOLVED", None)
    provider_status = _validated_torob_status(torob, payment)
    _record_reconciliation_observation(payment.pk, provider_status.status, token)
    if provider_status.status == "REVERT":
        if payment.verified_at is not None:
            _record_provider_uncertainty(
                payment.pk,
                token,
                "TorobPay Status conflicts with previously confirmed Verify evidence.",
                callback_status="REVERT",
            )
            return "UNRESOLVED", None
        record_failed_callback(
            payment.pk, callback_status="REVERT", ownership_token=token
        )
        return "REVERT", None
    if provider_status.status in {"VERIFY", "SETTLE"}:
        result = _reconcile_torobpay_claimed(payment.pk, token, torob_service=torob)
        return ("SETTLE", result) if result is not None else ("UNRESOLVED", None)
    # Status=PENDING combines NEW, IPG, and W_FOR_VERIFY. The documented
    # Revert precondition is specifically W_FOR_VERIFY, which this API result
    # cannot distinguish. Do not issue Revert based on ambiguous PENDING.
    _record_provider_uncertainty(
        payment.pk,
        token,
        "TorobPay failure is not confirmed; payment remains unresolved.",
        callback_status="FAILED",
    )
    return "UNRESOLVED", None


@transaction.atomic
def record_failed_callback(
    payment_id,
    *,
    callback_status,
    gateway_code=None,
    gateway_message="",
    gateway_response=None,
    ownership_token=None,
):
    """Record a definite failure without downgrading paid or fulfilled orders."""
    order, payments, payment = lock_order_and_payments_for_payment(payment_id)

    if (
        payment.status == Payment.Status.PAID
        or payment.attempt_lifecycle == Payment.AttemptLifecycle.TERMINAL
        or payment.verified_at is not None
    ):
        return payment, order
    if ownership_token is not None and not _has_provider_operation_ownership(
        payment, ownership_token
    ):
        return payment, order

    payment.status_from_gateway = callback_status
    payment.manual_review_required = False
    payment.last_reconciliation_outcome = callback_status[:64]
    payment.gateway_code = gateway_code
    payment.gateway_message = gateway_message[:255]
    if gateway_response is not None:
        payment.gateway_response = gateway_response

    if payment.status == Payment.Status.PENDING:
        payment.status = Payment.Status.FAILED
    payment.attempt_lifecycle = Payment.AttemptLifecycle.TERMINAL
    payment.provider_operation_stage = (
        "revert_confirmed" if payment.gateway == Payment.Gateway.TOROBPAY else ""
    )

    payment.save(
        update_fields=(
            "status",
            "attempt_lifecycle",
            "status_from_gateway",
            "manual_review_required",
            "last_reconciliation_outcome",
            "gateway_code",
            "gateway_message",
            "gateway_response",
            "provider_operation_stage",
            "updated_at",
        )
    )

    has_paid_payment = any(
        candidate.status == Payment.Status.PAID for candidate in payments
    )
    if not has_paid_payment and order.status in (
        Order.Status.PENDING,
        Order.Status.PAYMENT_FAILED,
    ):
        order.status = Order.Status.PAYMENT_FAILED
        order.save(update_fields=("status", "updated_at"))
    return payment, order


@transaction.atomic
def record_verification_uncertainty(
    payment_id,
    *,
    gateway_message,
    gateway_response=None,
    callback_status="OK",
    gateway_code=None,
    ownership_token=None,
):
    """Persist safe diagnostics while keeping an uncertain payment retryable."""
    _order, _payments, payment = lock_order_and_payments_for_payment(payment_id)
    if (
        payment.status == Payment.Status.PAID
        or payment.attempt_lifecycle == Payment.AttemptLifecycle.TERMINAL
    ):
        return payment
    if ownership_token is not None and not _has_provider_operation_ownership(
        payment, ownership_token
    ):
        return payment
    if payment.attempt_lifecycle == Payment.AttemptLifecycle.OPEN:
        payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
    payment.status_from_gateway = callback_status
    payment.gateway_message = gateway_message[:255]
    payment.manual_review_required = True
    payment.last_reconciliation_outcome = "unresolved"
    if gateway_code is not None:
        payment.gateway_code = gateway_code
    if gateway_response is not None:
        payment.gateway_response = gateway_response
    payment.save(
        update_fields=(
            "status_from_gateway",
            "manual_review_required",
            "last_reconciliation_outcome",
            "gateway_code",
            "attempt_lifecycle",
            "gateway_message",
            "gateway_response",
            "updated_at",
        )
    )
    return payment


@transaction.atomic
def finalize_verified_payment(
    payment_id,
    *,
    authority,
    verification: PaymentVerificationResult,
    provider_operation_token=None,
):
    """Finalize verified gateway state exactly once under row locks."""
    order, payments, payment = lock_order_and_payments_for_payment(payment_id)
    if provider_operation_token is not None and not _has_provider_operation_ownership(
        payment, provider_operation_token
    ):
        raise ValidationError("Provider operation ownership has expired.")
    previous_order_status = order.status
    expected_reference = (
        payment.transaction_id
        if payment.gateway == Payment.Gateway.TOROBPAY
        else payment.authority
    )
    if expected_reference != authority:
        message = (
            "Payment authority does not match."
            if payment.gateway == Payment.Gateway.ZARINPAL
            else "Payment reference does not match."
        )
        raise ValidationError(message)

    if (
        payment.status in (Payment.Status.FAILED, Payment.Status.CANCELLED)
        and payment.attempt_lifecycle == Payment.AttemptLifecycle.TERMINAL
    ):
        payment.manual_review_required = True
        payment.last_reconciliation_outcome = "late_success_conflict"
        payment.save(
            update_fields=(
                "manual_review_required",
                "last_reconciliation_outcome",
                "updated_at",
            )
        )
        _flag_manual_review(
            order, LATE_SUCCESS_CONFLICT_REVIEW_REASON, keep_status=True
        )
        logger.critical(
            "A terminal failed payment later returned authoritative success evidence.",
            extra={"payment_id": payment.id, "order_id": order.id},
        )
        return PaymentFinalizationResult(
            payment.id,
            order.id,
            order_paid=False,
            requires_manual_review=True,
            reason="manual_review",
        )

    previously_verified = (
        payment.status == Payment.Status.PAID and payment.verified_at is not None
    )
    if previously_verified:
        if (
            payment.ref_id
            and verification.ref_id
            and payment.ref_id != verification.ref_id
        ):
            _flag_manual_review(
                order,
                VERIFICATION_CONFLICT_REVIEW_REASON,
                keep_status=True,
            )
            logger.critical(
                "Repeated verification conflicted with stored paid evidence.",
                extra={"payment_id": payment.id, "order_id": order.id},
            )
            return PaymentFinalizationResult(
                payment.id,
                order.id,
                order_paid=order.status != Order.Status.CANCELLED,
                requires_manual_review=True,
                reason="manual_review",
            )
    else:
        _mark_payment_paid(payment, verification)

    if order.status == Order.Status.CANCELLED:
        payment.manual_review_required = True
        payment.save(update_fields=("manual_review_required", "updated_at"))
        _flag_manual_review(order, CANCELLED_ORDER_REVIEW_REASON, keep_status=True)
        logger.critical(
            "Verified payment received for cancelled order.",
            extra={"payment_id": payment.id, "order_id": order.id},
        )
        return PaymentFinalizationResult(
            payment.id,
            order.id,
            order_paid=False,
            requires_manual_review=True,
            reason="order_cancelled",
        )

    other_paid_payments = [
        candidate
        for candidate in payments
        if candidate.pk != payment.pk and candidate.status == Payment.Status.PAID
    ]
    if other_paid_payments:
        payment.manual_review_required = True
        payment.save(update_fields=("manual_review_required", "updated_at"))
        _flag_manual_review(
            order,
            MULTIPLE_PAID_PAYMENTS_REVIEW_REASON,
            keep_status=order.status
            in (Order.Status.PROCESSING, Order.Status.SHIPPED, Order.Status.DELIVERED),
        )
        logger.critical(
            "Multiple payment attempts verified for one order.",
            extra={"payment_id": payment.id, "order_id": order.id},
        )
        return PaymentFinalizationResult(
            payment.id,
            order.id,
            order_paid=True,
            requires_manual_review=True,
            reason="manual_review",
        )

    fulfillment_statuses = (
        Order.Status.PROCESSING,
        Order.Status.SHIPPED,
        Order.Status.DELIVERED,
    )
    if order.status in fulfillment_statuses and not order.stock_reduced:
        _flag_manual_review(order, INCONSISTENT_ORDER_REVIEW_REASON, keep_status=True)
        logger.critical(
            "Verified payment found fulfillment order without reduced stock.",
            extra={"payment_id": payment.id, "order_id": order.id},
        )
        return PaymentFinalizationResult(
            payment.id,
            order.id,
            order_paid=True,
            requires_manual_review=True,
            reason="manual_review",
        )

    existing_review_reason = (
        order.manual_review_reason if order.requires_manual_review else ""
    )
    stock_was_reduced = order.stock_reduced
    try:
        with transaction.atomic():
            cart = lock_user_cart(order.user_id)
            finalized_order = finalize_locked_order_inventory(order)
            _finalize_cart(payment, finalized_order, payments, cart)
    except CouponCapacityUnavailable:
        order.refresh_from_db()
        _flag_manual_review(order, COUPON_REVIEW_REASON, keep_status=False)
        logger.critical(
            "Verified payment could not consume its coupon reservation.",
            extra={"payment_id": payment.id, "order_id": order.id},
        )
        return PaymentFinalizationResult(
            payment.id,
            order.id,
            order_paid=True,
            requires_manual_review=True,
            reason="manual_review",
        )
    except CouponRedemptionInconsistent:
        order.refresh_from_db()
        _flag_manual_review(
            order,
            COUPON_REDEMPTION_REVIEW_REASON,
            keep_status=False,
        )
        logger.critical(
            "Verified payment found an inconsistent coupon reservation.",
            extra={"payment_id": payment.id, "order_id": order.id},
        )
        return PaymentFinalizationResult(
            payment.id,
            order.id,
            order_paid=True,
            requires_manual_review=True,
            reason="manual_review",
        )
    except InventoryUnavailable:
        order.refresh_from_db()
        _flag_manual_review(order, INVENTORY_REVIEW_REASON, keep_status=False)
        logger.critical(
            "Verified payment could not be finalized because stock was insufficient.",
            extra={"payment_id": payment.id, "order_id": order.id},
        )
        return PaymentFinalizationResult(
            payment.id,
            order.id,
            order_paid=True,
            requires_manual_review=True,
            reason="manual_review",
        )
    except IntegrityError:
        order.refresh_from_db()
        _flag_manual_review(order, LOCAL_CONSTRAINT_REVIEW_REASON, keep_status=False)
        logger.exception(
            "Verified payment local finalization hit a database constraint.",
            extra={"payment_id": payment.id, "order_id": order.id},
        )
        return PaymentFinalizationResult(
            payment.id,
            order.id,
            order_paid=True,
            requires_manual_review=True,
            reason="manual_review",
        )
    except ValidationError:
        order.refresh_from_db()
        _flag_manual_review(order, LOCAL_VALIDATION_REVIEW_REASON, keep_status=False)
        logger.exception(
            "Verified payment local finalization validation was unexpected.",
            extra={"payment_id": payment.id, "order_id": order.id},
        )
        return PaymentFinalizationResult(
            payment.id,
            order.id,
            order_paid=True,
            requires_manual_review=True,
            reason="manual_review",
        )

    if (
        existing_review_reason in RECOVERABLE_REVIEW_REASONS
        and not stock_was_reduced
        and finalized_order.stock_reduced
        and payment.cart_finalized
        and finalized_order.requires_manual_review
        and finalized_order.manual_review_reason == existing_review_reason
    ):
        finalized_order.requires_manual_review = False
        finalized_order.manual_review_reason = ""
        finalized_order.save(
            update_fields=(
                "requires_manual_review",
                "manual_review_reason",
                "updated_at",
            )
        )

    if (
        previous_order_status != Order.Status.PAID
        and finalized_order.status == Order.Status.PAID
    ):
        notify_order_status_after_commit(finalized_order, Order.Status.PAID)

    return PaymentFinalizationResult(
        payment.id,
        finalized_order.id,
        order_paid=True,
        requires_manual_review=finalized_order.requires_manual_review,
        reason=("manual_review" if finalized_order.requires_manual_review else ""),
    )


def _mark_payment_paid(payment, verification):
    now = timezone.now()
    payment.status = Payment.Status.PAID
    payment.attempt_lifecycle = Payment.AttemptLifecycle.TERMINAL
    payment.manual_review_required = False
    payment.last_reconciliation_outcome = "verified"
    payment.provider_operation_stage = "settlement_confirmed"
    payment.status_from_gateway = "OK"
    payment.gateway_code = verification.code
    payment.gateway_message = verification.message[:255]
    payment.ref_id = verification.ref_id
    if payment.gateway == Payment.Gateway.TOROBPAY:
        payment.provider_transaction_id = verification.ref_id or ""
    payment.card_pan = verification.card_pan
    payment.card_hash = verification.card_hash
    payment.fee = verification.fee
    payment.fee_type = verification.fee_type
    payment.gateway_response = verification.gateway_response
    payment.paid_at = payment.paid_at or now
    payment.verified_at = payment.verified_at or now
    payment.save(
        update_fields=(
            "status",
            "attempt_lifecycle",
            "manual_review_required",
            "last_reconciliation_outcome",
            "provider_operation_stage",
            "status_from_gateway",
            "gateway_code",
            "gateway_message",
            "ref_id",
            "provider_transaction_id",
            "card_pan",
            "card_hash",
            "fee",
            "fee_type",
            "gateway_response",
            "paid_at",
            "verified_at",
            "updated_at",
        )
    )


def _flag_manual_review(order, reason, *, keep_status):
    if not keep_status:
        order.status = Order.Status.PAID
    existing_reason = order.manual_review_reason if order.requires_manual_review else ""
    existing_priority = REVIEW_REASON_PRIORITY.get(existing_reason, float("inf"))
    new_priority = REVIEW_REASON_PRIORITY[reason]
    if not existing_reason or new_priority > existing_priority:
        order.manual_review_reason = reason
    order.requires_manual_review = True
    order.save(
        update_fields=(
            "status",
            "requires_manual_review",
            "manual_review_reason",
            "updated_at",
        )
    )


def _finalize_cart(payment, order, locked_payments, cart):
    if payment.cart_finalized:
        return

    if any(
        candidate.pk != payment.pk and candidate.cart_finalized
        for candidate in locked_payments
    ):
        payment.cart_finalized = True
        payment.save(update_fields=("cart_finalized", "updated_at"))
        return

    purchased_quantities = Counter()
    cart_item_snapshots = {}
    for item in order.items.order_by("pk"):
        purchased_quantities[item.product_id] += item.quantity
        if item.product_id not in cart_item_snapshots:
            cart_item_snapshots[item.product_id] = item.cart_item_id_snapshot
        elif cart_item_snapshots[item.product_id] != item.cart_item_id_snapshot:
            cart_item_snapshots[item.product_id] = None

    if cart:
        cart_items = {
            item.product_id: item
            for item in lock_cart_items(cart, purchased_quantities)
        }
        for product_id, purchased_quantity in purchased_quantities.items():
            cart_item = cart_items.get(product_id)
            if cart_item is None:
                continue
            snapshot_id = cart_item_snapshots.get(product_id)
            if snapshot_id is None or cart_item.pk != snapshot_id:
                continue
            if cart_item.quantity <= purchased_quantity:
                cart_item.delete()
            else:
                cart_item.quantity -= purchased_quantity
                cart_item.save(update_fields=("quantity",))

    payment.cart_finalized = True
    payment.save(update_fields=("cart_finalized", "updated_at"))
