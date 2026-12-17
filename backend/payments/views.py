import logging
import re
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import HttpResponseRedirect
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator

from orders.models import Order
from payments.models import Payment
from payments.pricing import calculate_payment_quote
from payments.serializers import (
    LegacyPaymentVerificationResponseSerializer,
    PaymentRequestSerializer,
    PaymentSerializer,
)
from payments.services import (
    finalize_verified_payment,
    record_verification_uncertainty,
    reconcile_torobpay_payment,
    revert_torobpay_payment,
)
from payments.services.zarinpal import (
    ZarinPalError,
    ZarinPalService,
    ZarinPalTransportError,
    ZarinPalVerificationError,
)
from payments.services.torobpay import TorobPayError, TorobPayService
from payments.services import toman_to_rial

logger = logging.getLogger(__name__)
AUTHORITY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


class PaymentRequestView(APIView):
    permission_classes = (IsAuthenticated,)

    @extend_schema(
        request=PaymentRequestSerializer,
        responses={
            status.HTTP_201_CREATED: PaymentSerializer,
            status.HTTP_400_BAD_REQUEST: OpenApiResponse(
                description=(
                    "Malformed input, a non-payable order, insufficient stock, or "
                    "a safe gateway request failure. Validation responses use DRF "
                    "field-keyed errors; gateway failures use a detail list."
                )
            ),
            status.HTTP_401_UNAUTHORIZED: OpenApiResponse(
                description="JWT authentication is missing or invalid."
            ),
            status.HTTP_403_FORBIDDEN: OpenApiResponse(
                description=("The authenticated non-staff user does not own the order.")
            ),
        },
    )
    def post(self, request):
        serializer = PaymentRequestSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        try:
            payment = serializer.save()
        except DjangoValidationError as exc:
            return Response(
                {"detail": exc.messages},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(PaymentSerializer(payment).data, status=status.HTTP_201_CREATED)


class PaymentOptionsView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        order_id = request.query_params.get("order_id")
        try:
            order = Order.objects.prefetch_related("items").get(pk=order_id)
        except (Order.DoesNotExist, TypeError, ValueError):
            return Response({"detail": "سفارش پیدا نشد."}, status=404)
        if not request.user.is_staff and order.user_id != request.user.id:
            return Response({"detail": "دسترسی به این سفارش مجاز نیست."}, status=403)
        active = order.payments.filter(
            attempt_lifecycle__in=(
                Payment.AttemptLifecycle.OPEN,
                Payment.AttemptLifecycle.UNCERTAIN,
            )
        ).first()
        if active is not None:
            subtotal = active.subtotal_amount
            coupon_discount = active.coupon_discount_amount
            quote_data = {
                "subtotal_amount": subtotal,
                "coupon_discount_amount": coupon_discount,
                "online_discount_percentage": active.online_discount_percentage,
                "online_discount_amount": active.online_discount_amount,
                "shipping_amount": active.shipping_amount,
                "total_amount": active.amount,
                "available": True,
            }
            torob_data = {
                **quote_data,
                "online_discount_percentage": 0,
                "online_discount_amount": 0,
                "eligible": active.gateway == Payment.Gateway.TOROBPAY,
                "title_message": "",
                "description": "",
                "available": active.gateway == Payment.Gateway.TOROBPAY,
            }
            return Response(
                {
                    "discount_percentage": active.online_discount_percentage,
                    "active_gateway": active.gateway,
                    "active_attempt_lifecycle": active.attempt_lifecycle,
                    "active_request_stage": active.request_stage,
                    "zarinpal": {
                        **quote_data,
                        "available": active.gateway == Payment.Gateway.ZARINPAL,
                    },
                    "torobpay": torob_data,
                }
            )
        zarin_quote = calculate_payment_quote(order, Payment.Gateway.ZARINPAL)
        torob_quote = calculate_payment_quote(order, Payment.Gateway.TOROBPAY)
        torob = {"eligible": False, "title_message": "", "description": ""}
        if 200_000 <= toman_to_rial(torob_quote.total_amount) <= 1_000_000_000:
            try:
                torob = TorobPayService().eligible(
                    toman_to_rial(torob_quote.total_amount), cache_ttl=20
                )
            except TorobPayError:
                # Provider availability failures must hide the option.
                pass
        return Response(
            {
                "discount_percentage": zarin_quote.online_discount_percentage,
                "active_attempt_lifecycle": None,
                "active_request_stage": None,
                "zarinpal": _quote_data(zarin_quote),
                "torobpay": {
                    **_quote_data(torob_quote),
                    **torob,
                    "available": torob["eligible"],
                },
            }
        )


def _quote_data(quote):
    return {
        "subtotal_amount": quote.subtotal_amount,
        "coupon_discount_amount": quote.coupon_discount_amount,
        "online_discount_percentage": quote.online_discount_percentage,
        "online_discount_amount": quote.online_discount_amount,
        "shipping_amount": quote.shipping_amount,
        "total_amount": quote.total_amount,
        "available": True,
    }


class ZarinPalCallbackView(APIView):
    permission_classes = (AllowAny,)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="Authority",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Opaque ZarinPal payment authority. Missing or invalid values "
                    "redirect to the storefront failure page."
                ),
            ),
            OpenApiParameter(
                name="Status",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=("OK", "NOK"),
                description=(
                    "Gateway callback status. NOK and invalid or missing values "
                    "redirect to the storefront failure page."
                ),
            ),
            OpenApiParameter(
                name="Location",
                type=OpenApiTypes.URI,
                location=OpenApiParameter.HEADER,
                response=[status.HTTP_302_FOUND],
                description=(
                    "Storefront success or failure URL. Success redirects include "
                    "the order id and public payment reference; failures include a "
                    "safe reason code and, when known, the order id."
                ),
            ),
        ],
        responses={
            status.HTTP_302_FOUND: OpenApiResponse(
                description=(
                    "Redirects the browser to the configured storefront payment "
                    "success or failure page. The response has no body."
                )
            )
        },
    )
    def get(self, request):
        authority = str(request.query_params.get("Authority") or "").strip()
        if not authority:
            logger.warning("ZarinPal callback received without an authority.")
            return self._failure_redirect("missing_authority")
        if not AUTHORITY_PATTERN.fullmatch(authority):
            logger.warning("ZarinPal callback received an invalid authority format.")
            return self._failure_redirect("payment_not_found")

        gateway_status = str(request.query_params.get("Status") or "").strip().upper()
        if gateway_status not in {"OK", "NOK"}:
            logger.warning(
                "ZarinPal callback received an invalid status.",
                extra={"callback_status": gateway_status[:20]},
            )
            return self._failure_redirect("invalid_callback_status")

        payment = (
            Payment.objects.select_related("order").filter(authority=authority).first()
        )
        if payment is None or payment.order_id is None or payment.amount <= 0:
            logger.warning("ZarinPal callback payment could not be found.")
            return self._failure_redirect("payment_not_found")

        if gateway_status == "NOK":
            # NOK is an unauthenticated browser observation. Zarinpal does not
            # document it as proof that the authority can never be paid.
            record_verification_uncertainty(
                payment.id,
                callback_status="NOK",
                gateway_message=(
                    "ZarinPal returned a NOK browser callback; "
                    "reconciliation is required."
                ),
            )
            return self._failure_redirect(
                "verification_unavailable",
                order_id=payment.order_id,
            )

        if self._is_fully_finalized(payment):
            if payment.order.status == payment.order.Status.CANCELLED:
                return self._failure_redirect(
                    "order_cancelled",
                    order_id=payment.order_id,
                )
            return self._success_redirect(payment)

        record_verification_uncertainty(
            payment.id,
            callback_status="OK",
            gateway_message=(
                "ZarinPal success callback received; server " "verification is pending."
            ),
        )

        try:
            verification = ZarinPalService().verify_payment(
                authority=payment.authority,
                amount=payment.amount,
            )
        except ZarinPalVerificationError as exc:
            record_verification_uncertainty(
                payment.id,
                callback_status="OK",
                gateway_code=exc.code,
                gateway_message=(
                    "ZarinPal verification did not provide success " "confirmation."
                ),
                gateway_response=exc.gateway_response,
            )
            logger.warning(
                "ZarinPal verification was rejected.",
                extra={"payment_id": payment.id, "order_id": payment.order_id},
            )
            return self._failure_redirect(
                "verification_failed",
                order_id=payment.order_id,
            )
        except (ZarinPalTransportError, ZarinPalError) as exc:
            record_verification_uncertainty(
                payment.id,
                gateway_message="Verification could not be completed.",
                gateway_response=exc.gateway_response,
            )
            logger.warning(
                "ZarinPal verification could not be completed.",
                extra={"payment_id": payment.id, "order_id": payment.order_id},
            )
            return self._failure_redirect(
                "verification_unavailable",
                order_id=payment.order_id,
            )

        try:
            result = finalize_verified_payment(
                payment.id,
                authority=authority,
                verification=verification,
            )
        except DjangoValidationError:
            logger.error(
                "Local payment finalization validation failed.",
                extra={"payment_id": payment.id, "order_id": payment.order_id},
            )
            return self._failure_redirect(
                "finalization_failed",
                order_id=payment.order_id,
            )

        payment.refresh_from_db()
        if not result.order_paid:
            return self._failure_redirect(result.reason, order_id=result.order_id)
        return self._success_redirect(payment)

    def _is_fully_finalized(self, payment):
        order = payment.order
        return payment.status == Payment.Status.PAID and (
            (order.stock_reduced and payment.cart_finalized)
            or order.requires_manual_review
            or order.status == order.Status.CANCELLED
        )

    def _success_redirect(self, payment):
        return self._redirect(
            "/payment/success",
            order_id=payment.order_id,
            ref_id=payment.ref_id,
        )

    def _failure_redirect(self, reason, *, order_id=None):
        return self._redirect(
            "/payment/failed",
            order_id=order_id,
            reason=reason,
        )

    def _redirect(self, path, **parameters):
        query = urlencode(
            {key: value for key, value in parameters.items() if value not in (None, "")}
        )
        location = f"{settings.FRONTEND_BASE_URL.rstrip('/')}{path}"
        if query:
            location = f"{location}?{query}"
        return HttpResponseRedirect(location)


class PaymentVerifyView(APIView):
    permission_classes = (AllowAny,)

    @extend_schema(
        request=None,
        responses={
            status.HTTP_410_GONE: LegacyPaymentVerificationResponseSerializer,
        },
    )
    def post(self, request):
        return Response(
            {"detail": "This legacy verification endpoint is no longer available."},
            status=status.HTTP_410_GONE,
        )


@method_decorator(csrf_exempt, name="dispatch")
class TorobPayCallbackView(APIView):
    permission_classes = (AllowAny,)

    def post(self, request):
        transaction_id = str(request.data.get("transactionId") or "").strip()
        state = str(request.data.get("state") or "").strip().upper()
        raw_amount = request.data.get("amount")
        if not transaction_id or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,64}", transaction_id
        ):
            return _torob_redirect("payment_not_found")
        payment = (
            Payment.objects.select_related("order")
            .filter(
                transaction_id=transaction_id,
                gateway=Payment.Gateway.TOROBPAY,
            )
            .first()
        )
        if payment is None:
            return _torob_redirect("payment_not_found")
        if not isinstance(raw_amount, (str, int)) or isinstance(raw_amount, bool):
            return _torob_redirect("invalid_amount", payment.order_id)
        amount_value = str(raw_amount)
        if not re.fullmatch(r"[0-9]{1,12}", amount_value):
            return _torob_redirect("invalid_amount", payment.order_id)
        amount = int(amount_value)
        if amount != toman_to_rial(payment.amount):
            logger.warning(
                "TorobPay callback amount did not match local payment.",
                extra={"payment_id": payment.pk},
            )
            return _torob_redirect("invalid_amount", payment.order_id)
        if state == "FAILED":
            if payment.status == Payment.Status.PAID:
                return _torob_redirect("success", payment.order_id)
            if (
                payment.status == Payment.Status.FAILED
                and payment.attempt_lifecycle == Payment.AttemptLifecycle.TERMINAL
            ):
                return _torob_redirect("cancelled_or_failed", payment.order_id)
            if not payment.gateway_token:
                record_verification_uncertainty(
                    payment.pk,
                    callback_status="FAILED",
                    gateway_message="TorobPay payment token is unavailable.",
                )
                return _torob_redirect("verification_unavailable", payment.order_id)
            try:
                outcome, finalized = revert_torobpay_payment(payment.pk)
            except (TorobPayError, DjangoValidationError):
                logger.warning(
                    "TorobPay failed callback could not be reconciled.",
                    extra={"payment_id": payment.pk, "order_id": payment.order_id},
                )
                return _torob_redirect("verification_unavailable", payment.order_id)
            if outcome == "REVERT":
                return _torob_redirect("cancelled_or_failed", payment.order_id)
            if outcome == "PAID":
                return _torob_redirect("success", payment.order_id)
            if outcome == "SETTLE" and finalized is not None:
                return _torob_redirect(
                    "success" if finalized.order_paid else finalized.reason,
                    payment.order_id,
                )
            return _torob_redirect("verification_unavailable", payment.order_id)
        if state != "OK":
            return _torob_redirect("invalid_callback_status", payment.order_id)
        if payment.status == Payment.Status.PAID:
            if payment.order.requires_manual_review:
                return _torob_redirect("manual_review", payment.order_id)
            return _torob_redirect("success", payment.order_id)
        if not payment.gateway_token:
            record_verification_uncertainty(
                payment.pk, gateway_message="TorobPay token is unavailable."
            )
            return _torob_redirect("verification_unavailable", payment.order_id)

        record_verification_uncertainty(
            payment.pk,
            callback_status="OK",
            gateway_message=(
                "TorobPay success callback received; provider "
                "verification is pending."
            ),
        )

        try:
            finalized = reconcile_torobpay_payment(payment.pk, allow_verify=True)
        except (TorobPayError, DjangoValidationError):
            logger.warning(
                "TorobPay callback could not be reconciled.",
                extra={"payment_id": payment.pk, "order_id": payment.order_id},
            )
            return _torob_redirect("verification_unavailable", payment.order_id)
        if finalized is None:
            return _torob_redirect("verification_unavailable", payment.order_id)
        return _torob_redirect(
            "success" if finalized.order_paid else finalized.reason, payment.order_id
        )


def _torob_redirect(reason, order_id=None):
    path = "/payment/success" if reason == "success" else "/payment/failed"
    query = urlencode(
        {
            key: value
            for key, value in {"order_id": order_id, "reason": reason}.items()
            if value
        }
    )
    location = f"{settings.FRONTEND_BASE_URL.rstrip('/')}{path}"
    return HttpResponseRedirect(f"{location}?{query}" if query else location)
