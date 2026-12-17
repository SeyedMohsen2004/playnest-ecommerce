from unittest.mock import Mock, patch

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from accounts.models import User
from orders.models import Order, OrderItem
from payments.models import Payment
from payments.models import PaymentSettings
from payments.services import build_torobpay_payload, toman_to_rial
from payments.services.torobpay import (
    TorobPayError,
    TorobPayService,
    TorobPayTransportError,
    TorobPayTokenResult,
)
from payments.services.torobpay import TorobPayOperationResult
from products.models import Brand, Category, Product
from rest_framework_simplejwt.tokens import RefreshToken

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def torob_settings(settings):
    settings.TOROBPAY_CLIENT_ID = "client"
    settings.TOROBPAY_CLIENT_SECRET = "secret"
    settings.TOROBPAY_USERNAME = "merchant-user"
    settings.TOROBPAY_PASSWORD = "merchant-password"
    settings.TOROBPAY_BASE_URL = "https://cpg.torobpay.com"
    settings.TOROBPAY_RETURN_URL = (
        "https://api.example.invalid/api/v1/payments/torobpay/callback/"
    )


@pytest.fixture
def torob_payment(db):
    user = User.objects.create_user(
        phone_number="09120000002",
        password="StrongPass!42",
        is_active=True,
        is_phone_verified=True,
    )
    category = Category.objects.create(name="بازی آموزشی", slug="learning-toy")
    brand = Brand.objects.create(name="Brand", slug="brand")
    product = Product.objects.create(
        category=category,
        brand=brand,
        name="Toy",
        slug="toy",
        sku="TOROB-1",
        price=100_000,
        stock=10,
        age_group=Product.AgeGroup.THREE_TO_FIVE,
        gender=Product.Gender.UNISEX,
    )
    order = Order.objects.create(
        user=user,
        subtotal_amount=200_000,
        discount_amount=5_000,
        shipping_cost=50_000,
        total_amount=245_000,
        shipping_address="Address",
        postal_code="1234567890",
        recipient_name="Buyer Name",
        recipient_phone=user.phone_number,
        shipping_city="Tabriz",
        shipping_province="East Azerbaijan",
    )
    OrderItem.objects.create(
        order=order,
        product=product,
        product_name="Toy",
        product_price=100_000,
        quantity=2,
        line_total=200_000,
    )
    return Payment.objects.create(
        user=user,
        order=order,
        gateway=Payment.Gateway.TOROBPAY,
        amount=245_000,
        subtotal_amount=200_000,
        coupon_discount_amount=5_000,
        shipping_amount=50_000,
        transaction_id="tx-local-001",
    )


def response(payload, status=200):
    result = Mock(status_code=status)
    result.json.return_value = payload
    return result


def test_oauth_uses_documented_basic_auth_and_reuses_one_hour_token():
    TorobPayService.TOKEN_CACHE_KEY = "payments.torobpay.test.token"
    from django.core.cache import cache

    cache.delete(TorobPayService.TOKEN_CACHE_KEY)
    with patch(
        "payments.services.torobpay.requests.request",
        return_value=response({"access_token": "secret-jwt"}),
    ) as request:
        service = TorobPayService()
        assert service.access_token() == "secret-jwt"
        assert service.access_token() == "secret-jwt"
    assert request.call_count == 1
    assert request.call_args.kwargs["headers"]["Authorization"].startswith("Basic ")
    assert request.call_args.kwargs["json"] == {
        "username": "merchant-user",
        "password": "merchant-password",
    }


def test_eligibility_sends_rial_amount_and_parses_documented_envelope():
    TorobPayService.TOKEN_CACHE_KEY = "payments.torobpay.test.eligible"
    with (
        patch.object(TorobPayService, "access_token", return_value="jwt"),
        patch(
            "payments.services.torobpay.requests.request",
            return_value=response(
                {
                    "successful": True,
                    "response": {
                        "eligible": True,
                        "title_message": "Title",
                        "description": "Details",
                    },
                }
            ),
        ) as request,
    ):
        result = TorobPayService().eligible(2_450_000)
    assert result["eligible"] is True
    assert request.call_args.kwargs["params"] == {"amount": 2_450_000}


def test_eligibility_outside_provider_range_skips_network():
    with patch("payments.services.torobpay.requests.request") as request:
        assert TorobPayService().eligible(199_990)["eligible"] is False
        assert TorobPayService().eligible(1_000_000_010)["eligible"] is False
    request.assert_not_called()


@pytest.mark.parametrize("transaction_id", ("", "   ", None))
def test_operation_rejects_empty_transaction_reference(transaction_id):
    service = TorobPayService()
    with (
        patch.object(service, "access_token", return_value="jwt"),
        patch.object(
            service, "_request", return_value={"transactionId": transaction_id}
        ),
        pytest.raises(TorobPayError),
    ):
        service.revert("payment-token")


@pytest.mark.parametrize("transaction_id", ("", "   ", None))
def test_status_rejects_empty_transaction_reference(transaction_id):
    service = TorobPayService()
    with (
        patch.object(service, "access_token", return_value="jwt"),
        patch.object(
            service,
            "_request",
            return_value={
                "status": "REVERT",
                "amount": 2_450_000,
                "transactionId": transaction_id,
            },
        ),
        pytest.raises(TorobPayError),
    ):
        service.status("payment-token")


def test_operation_normalizes_integer_and_whitespace_transaction_references():
    service = TorobPayService()
    with (
        patch.object(service, "access_token", return_value="jwt"),
        patch.object(service, "_request", return_value={"transactionId": 123}),
    ):
        assert service.revert("payment-token").transaction_id == "123"
    with (
        patch.object(service, "access_token", return_value="jwt"),
        patch.object(service, "_request", return_value={"transactionId": " ref-1 "}),
    ):
        assert service.revert("payment-token").transaction_id == "ref-1"


def test_status_normalizes_transaction_reference():
    service = TorobPayService()
    with (
        patch.object(service, "access_token", return_value="jwt"),
        patch.object(
            service,
            "_request",
            return_value={
                "status": "REVERT",
                "amount": 100,
                "transactionId": " ref-1 ",
            },
        ),
    ):
        assert service.status("payment-token").transaction_id == "ref-1"


def test_create_payment_parses_response_and_validates_https_provider_url():
    with (
        patch.object(TorobPayService, "access_token", return_value="jwt"),
        patch(
            "payments.services.torobpay.requests.request",
            return_value=response(
                {
                    "successful": True,
                    "response": {
                        "paymentToken": "private-token",
                        "paymentPageUrl": "https://pay.torobpay.com/checkout?id=1",
                    },
                }
            ),
        ),
    ):
        result = TorobPayService().create_payment({"amount": 1})
    assert result.payment_token == "private-token"
    assert result.payment_page_url.startswith("https://pay.torobpay.com/")


@pytest.mark.parametrize(
    "url",
    (
        "http://pay.torobpay.com/checkout",
        "https://attacker.example/checkout",
        "https://torobpay.com.attacker.example/checkout",
    ),
)
def test_payment_url_rejects_untrusted_destinations(url):
    with pytest.raises(TorobPayError):
        TorobPayService.validate_payment_url(url)


def test_payload_uses_order_snapshots_and_converts_toman_to_rial(torob_payment):
    payload = build_torobpay_payload(torob_payment)
    assert toman_to_rial(245_000) == 2_450_000
    assert payload["amount"] == 2_450_000
    assert payload["discountAmount"] == 50_000
    assert payload["paymentMethodTypeDto"] == "ONLINE_CREDIT"
    assert payload["cartList"][0]["shippingAmount"] == 500_000
    assert payload["cartList"][0]["totalAmount"] == 2_500_000
    assert payload["cartList"][0]["taxAmount"] == 0
    assert payload["cartList"][0]["isTaxIncluded"] is False
    assert payload["cartList"][0]["isShipmentIncluded"] is True
    assert payload["cartList"][0]["cartItems"][0] == {
        "id": str(torob_payment.order.items.first().product_id),
        "name": "Toy",
        "count": 2,
        "amount": 1_000_000,
        "category": "بازی آموزشی",
        "commissionType": 0,
    }
    assert payload["city"] == "Tabriz"
    assert payload["province"] == "East Azerbaijan"
    assert "gateway_token" not in payload


def test_payload_fails_safely_when_required_customer_city_missing(torob_payment):
    torob_payment.order.shipping_city = ""
    with pytest.raises(ValidationError):
        build_torobpay_payload(torob_payment)


def test_callback_verifies_settles_and_finalizes_only_after_provider_success(
    client, torob_payment
):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.save(update_fields=("gateway_token",))
    status_result = TorobPayOperationResult("provider-001", "PENDING", 2_450_000)
    settled_status = TorobPayOperationResult("provider-001", "SETTLE", 2_450_000)
    operation = TorobPayOperationResult("provider-001")
    with (
        patch.object(
            TorobPayService, "status", side_effect=(status_result, settled_status)
        ),
        patch.object(TorobPayService, "verify", return_value=operation) as verify,
        patch.object(TorobPayService, "settle", return_value=operation) as settle,
    ):
        result = client.post(
            reverse("payments:torobpay-callback"),
            {
                "transactionId": torob_payment.transaction_id,
                "state": "OK",
                "amount": "2450000",
            },
        )
    torob_payment.refresh_from_db()
    torob_payment.order.refresh_from_db()
    assert result.status_code == 302
    assert "/payment/success" in result.url
    assert torob_payment.status == Payment.Status.PAID
    assert torob_payment.order.stock_reduced is True
    assert torob_payment.provider_transaction_id == "provider-001"
    assert torob_payment.verified_at is not None
    assert torob_payment.provider_operation_stage == "settlement_confirmed"
    verify.assert_called_once_with("private-payment-token")
    settle.assert_called_once_with("private-payment-token")


def test_callback_amount_mismatch_never_calls_provider_or_finalizes(
    client, torob_payment
):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.save(update_fields=("gateway_token",))
    with patch.object(TorobPayService, "status") as status_check:
        result = client.post(
            reverse("payments:torobpay-callback"),
            {
                "transactionId": torob_payment.transaction_id,
                "state": "OK",
                "amount": "1",
            },
        )
    torob_payment.refresh_from_db()
    assert "/payment/failed" in result.url
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.order.stock_reduced is False
    status_check.assert_not_called()


def failed_callback(client, payment, amount="2450000"):
    return client.post(
        reverse("payments:torobpay-callback"),
        {
            "transactionId": payment.transaction_id,
            "state": "FAILED",
            "amount": amount,
        },
    )


def test_failed_callback_keeps_ambiguous_pending_attempt_unresolved(
    client, torob_payment
):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.save(update_fields=("gateway_token",))
    with (
        patch.object(
            TorobPayService,
            "status",
            return_value=TorobPayOperationResult("provider-001", "PENDING", 2_450_000),
        ),
        patch.object(
            TorobPayService,
            "revert",
            return_value=TorobPayOperationResult("provider-001"),
        ) as revert,
        patch.object(TorobPayService, "verify") as verify,
        patch.object(TorobPayService, "settle") as settle,
    ):
        result = failed_callback(client, torob_payment)
    torob_payment.refresh_from_db()
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN
    assert torob_payment.order.status == Order.Status.PENDING
    assert "/payment/failed" in result.url
    revert.assert_not_called()
    verify.assert_not_called()
    settle.assert_not_called()


def test_legacy_failed_but_uncertain_attempt_is_still_reconciled(client, torob_payment):
    torob_payment.status = Payment.Status.FAILED
    torob_payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.save(update_fields=("status", "attempt_lifecycle", "gateway_token"))
    with (
        patch.object(
            TorobPayService,
            "status",
            return_value=TorobPayOperationResult("provider-001", "PENDING", 2_450_000),
        ),
        patch.object(
            TorobPayService,
            "revert",
            return_value=TorobPayOperationResult("provider-001"),
        ) as revert,
    ):
        result = failed_callback(client, torob_payment)
    torob_payment.refresh_from_db()
    assert "/payment/failed" in result.url
    assert torob_payment.status == Payment.Status.FAILED
    assert torob_payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN
    revert.assert_not_called()


def test_ambiguous_pending_failed_callback_does_not_issue_revert(client, torob_payment):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.save(update_fields=("gateway_token",))
    with (
        patch.object(
            TorobPayService,
            "revert",
        ),
        patch.object(
            TorobPayService,
            "status",
            return_value=TorobPayOperationResult("provider-001", "PENDING", 2_450_000),
        ),
    ):
        result = failed_callback(client, torob_payment)
    torob_payment.refresh_from_db()
    assert "/payment/failed" in result.url
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.status_from_gateway == "FAILED"
    assert torob_payment.order.status == Order.Status.PENDING


def test_revert_error_followed_by_authoritative_revert_marks_failure(
    client, torob_payment
):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.provider_transaction_id = "provider-001"
    torob_payment.save(update_fields=("gateway_token", "provider_transaction_id"))
    with (
        patch.object(
            TorobPayService,
            "status",
            return_value=TorobPayOperationResult("provider-001", "REVERT", 2_450_000),
        ) as status,
    ):
        failed_callback(client, torob_payment)
    torob_payment.refresh_from_db()
    assert torob_payment.status == Payment.Status.FAILED
    assert torob_payment.order.status == Order.Status.PAYMENT_FAILED
    status.assert_called_once()


@pytest.mark.parametrize("provider_state", ("PENDING", "VERIFY"))
def test_failed_callback_respects_ambiguous_pending_and_verified_lifecycle(
    client, torob_payment, provider_state
):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.save(update_fields=("gateway_token",))
    with (
        patch.object(TorobPayService, "revert") as revert,
        patch.object(
            TorobPayService,
            "status",
            side_effect=(
                (
                    TorobPayOperationResult("provider-001", "VERIFY", 2_450_000),
                    TorobPayOperationResult("provider-001", "SETTLE", 2_450_000),
                )
                if provider_state == "VERIFY"
                else None
            ),
            return_value=TorobPayOperationResult(
                "provider-001", provider_state, 2_450_000
            ),
        ),
        patch.object(TorobPayService, "verify") as verify,
        patch.object(TorobPayService, "settle") as settle,
    ):
        failed_callback(client, torob_payment)
    torob_payment.refresh_from_db()
    verify.assert_not_called()
    revert.assert_not_called()
    if provider_state == "VERIFY":
        # A fresh authoritative SETTLE Status ends reconciliation without
        # sending a redundant Settlement request.
        assert torob_payment.status == Payment.Status.PAID
        assert torob_payment.order.status == Order.Status.PAID
        settle.assert_not_called()
    else:
        assert torob_payment.status == Payment.Status.PENDING
        assert torob_payment.status_from_gateway == "FAILED"
        settle.assert_not_called()


def test_reconciliation_does_not_verify_status_only_pending(torob_payment):
    from payments.services import reconcile_torobpay_payment

    torob_payment.gateway_token = "private-payment-token"
    torob_payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
    torob_payment.status_from_gateway = ""
    torob_payment.save(
        update_fields=("gateway_token", "attempt_lifecycle", "status_from_gateway")
    )
    with (
        patch.object(
            TorobPayService,
            "status",
            return_value=TorobPayOperationResult("provider-001", "PENDING", 2_450_000),
        ),
        patch.object(TorobPayService, "verify") as verify,
        patch.object(TorobPayService, "settle") as settle,
    ):
        assert reconcile_torobpay_payment(torob_payment.pk) is None
    verify.assert_not_called()
    settle.assert_not_called()


def test_verify_evidence_is_persisted_and_ambiguous_settlement_is_not_retried(
    torob_payment,
):
    from payments.services import reconcile_torobpay_payment, revert_torobpay_payment

    torob_payment.status_from_gateway = "OK"
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.save(update_fields=("status_from_gateway", "gateway_token"))
    with (
        patch.object(
            TorobPayService,
            "status",
            return_value=TorobPayOperationResult("provider-001", "VERIFY", 2_450_000),
        ),
        patch.object(
            TorobPayService,
            "settle",
            side_effect=TorobPayTransportError("ambiguous timeout"),
        ) as settle,
        patch.object(TorobPayService, "revert") as revert,
    ):
        with pytest.raises(TorobPayTransportError):
            reconcile_torobpay_payment(torob_payment.pk)
    torob_payment.refresh_from_db()
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.verified_at is not None
    assert torob_payment.provider_transaction_id == "provider-001"
    assert torob_payment.provider_operation_stage == "settlement_sent"

    with (
        patch.object(
            TorobPayService,
            "status",
            return_value=TorobPayOperationResult("provider-001", "VERIFY", 2_450_000),
        ),
        patch.object(TorobPayService, "settle") as retry_settlement,
        patch.object(TorobPayService, "revert") as retry_revert,
    ):
        assert revert_torobpay_payment(torob_payment.pk) == ("UNRESOLVED", None)

    settle.assert_called_once_with("private-payment-token")
    revert.assert_not_called()
    retry_settlement.assert_not_called()
    retry_revert.assert_not_called()


def test_revert_error_with_settle_status_reconciles_success_safely(
    client, torob_payment
):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.save(update_fields=("gateway_token",))
    settled = TorobPayOperationResult("provider-001", "SETTLE", 2_450_000)
    with (
        patch.object(TorobPayService, "revert", side_effect=TorobPayError("timeout")),
        patch.object(TorobPayService, "status", side_effect=(settled, settled)),
        patch.object(TorobPayService, "verify") as verify,
        patch.object(TorobPayService, "settle") as settle,
    ):
        result = failed_callback(client, torob_payment)
    torob_payment.refresh_from_db()
    torob_payment.order.refresh_from_db()
    assert "/payment/success" in result.url
    assert torob_payment.status == Payment.Status.PAID
    assert torob_payment.order.stock_reduced is True
    verify.assert_not_called()
    settle.assert_not_called()


def test_invalid_failed_callback_amount_does_not_call_revert_or_change_state(
    client, torob_payment
):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.save(update_fields=("gateway_token",))
    with patch.object(TorobPayService, "revert") as revert:
        failed_callback(client, torob_payment, amount="1")
    torob_payment.refresh_from_db()
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.order.status == Order.Status.PENDING
    revert.assert_not_called()


def test_repeated_failed_callback_is_idempotent(client, torob_payment):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.save(update_fields=("gateway_token",))
    with (
        patch.object(
            TorobPayService,
            "status",
            side_effect=(
                TorobPayOperationResult("provider-001", "PENDING", 2_450_000),
                TorobPayOperationResult("provider-001", "PENDING", 2_450_000),
            ),
        ),
        patch.object(
            TorobPayService,
            "revert",
            return_value=TorobPayOperationResult("provider-001"),
        ) as revert,
    ):
        failed_callback(client, torob_payment)
        failed_callback(client, torob_payment)
    torob_payment.refresh_from_db()
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN
    assert torob_payment.order.status == Order.Status.PENDING
    revert.assert_not_called()


def test_revert_reference_mismatch_requires_matching_status_confirmation(
    client, torob_payment
):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.provider_transaction_id = "provider-expected"
    torob_payment.save(update_fields=("gateway_token", "provider_transaction_id"))
    with (
        patch.object(
            TorobPayService,
            "revert",
            return_value=TorobPayOperationResult("provider-other"),
        ),
        patch.object(
            TorobPayService,
            "status",
            return_value=TorobPayOperationResult("provider-other", "REVERT", 2_450_000),
        ),
    ):
        failed_callback(client, torob_payment)
    torob_payment.refresh_from_db()
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.status_from_gateway == "FAILED"


def test_failed_callback_never_downgrades_a_paid_payment(client, torob_payment):
    torob_payment.gateway_token = "private-payment-token"
    torob_payment.status = Payment.Status.PAID
    torob_payment.cart_finalized = True
    torob_payment.save(update_fields=("gateway_token", "status", "cart_finalized"))
    with patch.object(TorobPayService, "revert") as revert:
        result = failed_callback(client, torob_payment)
    torob_payment.refresh_from_db()
    assert "/payment/success" in result.url
    assert torob_payment.status == Payment.Status.PAID
    revert.assert_not_called()


def test_torob_payment_request_rechecks_eligibility_and_hides_gateway_token(
    client, torob_payment
):
    token = RefreshToken.for_user(torob_payment.user).access_token
    with (
        patch.object(
            TorobPayService,
            "eligible",
            return_value={"eligible": True, "title_message": "", "description": ""},
        ) as eligible,
        patch.object(
            TorobPayService,
            "create_payment",
            return_value=TorobPayTokenResult(
                "private-token", "https://pay.torobpay.com/checkout?id=1"
            ),
        ) as create,
    ):
        response = client.post(
            reverse("payments:request"),
            {"order_id": torob_payment.order_id, "gateway": "torobpay"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
    torob_payment.refresh_from_db()
    assert response.status_code == 201
    assert response.json()["payment_url"] == "https://pay.torobpay.com/checkout?id=1"
    assert response.json()["gateway"] == "torobpay"
    assert "gateway_token" not in response.json()
    assert "private-token" not in response.content.decode()
    eligible.assert_called_once_with(2_450_000)
    create.assert_called_once()
    assert torob_payment.gateway_token == "private-token"


def test_ambiguous_torobpay_token_creation_is_not_retried(client, torob_payment):
    token = RefreshToken.for_user(torob_payment.user).access_token
    with (
        patch.object(
            TorobPayService,
            "eligible",
            return_value={"eligible": True, "title_message": "", "description": ""},
        ) as eligible,
        patch.object(
            TorobPayService,
            "create_payment",
            side_effect=TorobPayTransportError("timeout"),
        ) as create,
    ):
        first = client.post(
            reverse("payments:request"),
            {"order_id": torob_payment.order_id, "gateway": "torobpay"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        second = client.post(
            reverse("payments:request"),
            {"order_id": torob_payment.order_id, "gateway": "torobpay"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    torob_payment.refresh_from_db()
    assert first.status_code == second.status_code == 201
    assert first.json()["payment_url"] is None
    assert first.json()["attempt_lifecycle"] == "uncertain"
    assert torob_payment.request_stage == Payment.RequestStage.CREATE_REQUEST_SENT
    assert create.call_count == 1
    assert eligible.call_count == 1


def test_public_options_return_authoritative_prices_and_only_safe_data(
    client, torob_payment
):
    torob_payment.delete()
    payment_settings = PaymentSettings.load()
    payment_settings.online_discount_percentage = 1
    payment_settings.save()
    token = RefreshToken.for_user(torob_payment.user).access_token
    with patch.object(
        TorobPayService,
        "eligible",
        return_value={
            "eligible": True,
            "title_message": "Title",
            "description": "Details",
        },
    ):
        response = client.get(
            reverse("payments:options"),
            {"order_id": torob_payment.order_id},
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
    assert response.status_code == 200
    data = response.json()
    assert data["zarinpal"]["online_discount_amount"] == 1_950
    assert data["zarinpal"]["shipping_amount"] == 50_000
    assert data["zarinpal"]["total_amount"] == 243_050
    assert data["torobpay"]["online_discount_amount"] == 0
    assert data["torobpay"]["total_amount"] == 245_000
    assert data["torobpay"]["eligible"] is True
    assert "client" not in response.content.decode()
