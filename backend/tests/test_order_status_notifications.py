from unittest.mock import patch

import pytest
from django.contrib import admin
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.test import RequestFactory, TestCase
import requests

from accounts.models import User
from accounts.services import SMSDeliveryError, send_transactional_sms_template
from orders.models import Order, OrderItem
from orders.services import cancel_order
from payments.models import Payment
from payments.services import finalize_verified_payment, record_failed_callback
from payments.services.zarinpal import PaymentVerificationResult
from products.models import Brand, Category, Product

pytestmark = pytest.mark.django_db


@pytest.fixture
def customer():
    return User.objects.create_user(
        "09123456001", "SyntheticPassword!42", is_phone_verified=True
    )


@pytest.fixture
def staff():
    return User.objects.create_superuser("09123456002", "SyntheticPassword!42")


@pytest.fixture
def order(customer):
    return Order.objects.create(
        user=customer,
        subtotal_amount=1000,
        total_amount=1000,
        shipping_address="Synthetic address",
        postal_code="1234567890",
        recipient_name="Synthetic recipient",
        recipient_phone=customer.phone_number,
    )


@pytest.fixture
def product():
    category = Category.objects.create(name="Notification toys", slug="notify-toys")
    brand = Brand.objects.create(name="Notification brand", slug="notify-brand")
    return Product.objects.create(
        category=category,
        brand=brand,
        name="Notification toy",
        slug="notification-toy",
        description="Synthetic test product.",
        sku="NOTIFY-001",
        price=1000,
        stock=5,
        age_group=Product.AgeGroup.THREE_TO_FIVE,
        gender=Product.Gender.UNISEX,
    )


def run_action(action, staff, queryset):
    request = RequestFactory().post("/admin/orders/order/")
    request.user = staff
    model_admin = admin.site._registry[Order]
    with patch.object(model_admin, "message_user"):
        getattr(model_admin, action)(request, queryset)


def test_transactional_sender_uses_verify_lookup_token_mapping(settings):
    settings.SMS_PROVIDER = "kavenegar"
    settings.KAVENEGAR_API_KEY = "synthetic-key"
    with patch(
        "accounts.services._kavenegar_request", return_value=["accepted"]
    ) as req:
        result = send_transactional_sms_template(
            "09120000000",
            "synthetic-order-template",
            token="42",
            token2="سفارش ارسال شد",
            token3="کد رهگیری پستی: TRACK-42",
        )

    assert result == ["accepted"]
    req.assert_called_once_with(
        "verify",
        "lookup",
        {
            "receptor": "09120000000",
            "token": "42",
            "token2": "سفارش ارسال شد",
            "token3": "کد رهگیری پستی: TRACK-42",
            "template": "synthetic-order-template",
        },
    )


def test_transactional_sender_requires_a_dedicated_template(settings):
    settings.SMS_PROVIDER = "kavenegar"
    with pytest.raises(ImproperlyConfigured, match="template is required"):
        send_transactional_sms_template(
            "09120000000", "", token="42", token2="ارسال شد", token3="سپاسگزاریم"
        )


def test_transactional_sender_uses_configured_kavenegar_timeout(settings):
    settings.SMS_PROVIDER = "kavenegar"
    settings.KAVENEGAR_API_KEY = "synthetic-key"
    settings.SMS_PROVIDER_TIMEOUT_SECONDS = 7
    with patch("accounts.services.requests.post") as post:
        post.return_value.json.return_value = {
            "return": {"status": 200},
            "entries": [],
        }
        send_transactional_sms_template(
            "09120000000",
            "synthetic-order-template",
            token="42",
            token2="ارسال شد",
            token3="از خرید شما سپاسگزاریم.",
        )

    assert post.call_args.kwargs["timeout"] == 7


@pytest.mark.parametrize(
    "failure",
    (
        requests.Timeout("synthetic transport issue"),
        SMSDeliveryError("synthetic API rejection"),
    ),
)
def test_transactional_sender_normalizes_failures_without_sensitive_logs(
    settings, caplog, failure
):
    settings.SMS_PROVIDER = "kavenegar"
    settings.KAVENEGAR_API_KEY = "synthetic-secret"
    with patch(
        "accounts.services._kavenegar_request", side_effect=failure
    ):
        with pytest.raises(SMSDeliveryError):
            send_transactional_sms_template(
                "09120000000",
                "synthetic-order-template",
                token="42",
                token2="ارسال شد",
                token3="از خرید شما سپاسگزاریم.",
            )

    assert "09120000000" not in caplog.text
    assert "synthetic-secret" not in caplog.text
    assert "Kavenegar failed to deliver a transactional SMS." in caplog.text


def test_missing_order_template_safely_skips_notification(order, settings, caplog):
    from orders.services import notify_order_status_after_commit

    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = ""
    with patch("accounts.services.send_transactional_sms_template") as send:
        notify_order_status_after_commit(order, Order.Status.PROCESSING)

    send.assert_not_called()
    assert "template is not configured" in caplog.text


@pytest.mark.parametrize("phone_number", ("", "0912345ABCD", "۰۹۱۲۳۴۵۶۷۸۹"))
def test_missing_or_invalid_recipient_phone_never_attempts_sms(
    order, settings, phone_number, caplog
):
    from orders.services import notify_order_status_after_commit

    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    order.recipient_phone = phone_number
    with patch("accounts.services.send_transactional_sms_template") as send:
        notify_order_status_after_commit(order, Order.Status.PROCESSING)

    send.assert_not_called()
    if phone_number:
        assert phone_number not in caplog.text


def test_rolled_back_transaction_never_sends_notification(order, staff, settings):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    order.status = Order.Status.PAID
    order.save(update_fields=("status",))
    with patch("accounts.services.send_transactional_sms_template") as send:
        with pytest.raises(RuntimeError, match="rollback test"):
            with transaction.atomic():
                run_action(
                    "mark_as_processing", staff, Order.objects.filter(pk=order.pk)
                )
                raise RuntimeError("rollback test")

    order.refresh_from_db()
    assert order.status == Order.Status.PAID
    send.assert_not_called()


def test_admin_processing_notification_is_after_commit(order, staff, settings):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    order.status = Order.Status.PAID
    order.save(update_fields=("status",))
    with patch("accounts.services.send_transactional_sms_template") as send:
        with TestCase.captureOnCommitCallbacks(execute=False) as callbacks:
            run_action(
                "mark_as_processing", staff, Order.objects.filter(pk=order.pk)
            )
            send.assert_not_called()
        assert len(callbacks) == 1
        callbacks[0]()

    send.assert_called_once_with(
        order.recipient_phone,
        "synthetic-order-template",
        token=str(order.pk),
        token2="آماده‌سازی سفارش آغاز شد",
        token3="از خرید شما سپاسگزاریم.",
    )


def test_shipped_notification_contains_tracking_code(order, staff, settings):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    order.status = Order.Status.PROCESSING
    order.postal_tracking_code = "POST-123"
    order.save(update_fields=("status", "postal_tracking_code"))
    with patch("accounts.services.send_transactional_sms_template") as send:
        with TestCase.captureOnCommitCallbacks(execute=True):
            run_action("mark_as_shipped", staff, Order.objects.filter(pk=order.pk))

    assert send.call_args.kwargs["token2"] == "سفارش ارسال شد"
    assert send.call_args.kwargs["token3"] == "کد رهگیری پستی: POST-123"


def test_delivered_notification(order, staff, settings):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    order.status = Order.Status.SHIPPED
    order.save(update_fields=("status",))
    with patch("accounts.services.send_transactional_sms_template") as send:
        with TestCase.captureOnCommitCallbacks(execute=True):
            run_action("mark_as_delivered", staff, Order.objects.filter(pk=order.pk))

    assert send.call_args.kwargs["token2"] == "سفارش تحویل داده شد"


def test_admin_cancellation_notifies_but_customer_cancellation_does_not(
    order, staff, settings
):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    with patch("accounts.services.send_transactional_sms_template") as send:
        with TestCase.captureOnCommitCallbacks(execute=True):
            run_action("mark_as_cancelled", staff, Order.objects.filter(pk=order.pk))
    assert send.call_count == 1
    assert send.call_args.kwargs["token2"] == "سفارش لغو شد"

    another_order = Order.objects.create(
        user=order.user,
        shipping_address="Synthetic address",
        postal_code="1234567890",
        recipient_name="Synthetic recipient",
        recipient_phone=order.recipient_phone,
    )
    with patch("accounts.services.send_transactional_sms_template") as send:
        cancel_order(another_order.pk)
    send.assert_not_called()

    paid_order = Order.objects.create(
        user=order.user,
        status=Order.Status.PAID,
        stock_reduced=True,
        shipping_address="Synthetic address",
        postal_code="1234567890",
        recipient_name="Synthetic recipient",
        recipient_phone=order.recipient_phone,
    )
    with patch("accounts.services.send_transactional_sms_template") as send:
        with TestCase.captureOnCommitCallbacks(execute=True):
            run_action(
                "mark_as_cancelled",
                staff,
                Order.objects.filter(pk=paid_order.pk),
            )
    send.assert_not_called()


def test_skipped_and_unchanged_admin_orders_do_not_notify(order, staff, settings):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    order.status = Order.Status.PAID
    order.save(update_fields=("status",))
    skipped = Order.objects.create(
        user=order.user,
        shipping_address="Synthetic address",
        postal_code="1234567890",
        recipient_name="Synthetic recipient",
        recipient_phone=order.recipient_phone,
    )
    selection = Order.objects.filter(pk__in=(order.pk, skipped.pk))
    with patch("accounts.services.send_transactional_sms_template") as send:
        with TestCase.captureOnCommitCallbacks(execute=True):
            run_action("mark_as_processing", staff, selection)
        run_action("mark_as_processing", staff, selection)
    send.assert_called_once()
    assert send.call_args.kwargs["token"] == str(order.pk)


def test_paid_payment_notifies_once_after_commit(
    customer, order, product, settings
):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    OrderItem.objects.create(
        order=order,
        product=product,
        product_name=product.name,
        product_price=1000,
        quantity=1,
        line_total=1000,
    )
    payment = Payment.objects.create(
        user=customer,
        order=order,
        amount=order.total_amount,
        authority="A" * 36,
    )
    verification = PaymentVerificationResult(
        code=100,
        message="Verified",
        ref_id="123456789",
        card_pan="603799******1234",
        card_hash="synthetic-card-hash",
        fee=0,
        fee_type="Merchant",
        gateway_response={},
    )
    with patch("accounts.services.send_transactional_sms_template") as send:
        with TestCase.captureOnCommitCallbacks(execute=False) as callbacks:
            finalize_verified_payment(
                payment.pk, authority=payment.authority, verification=verification
            )
            finalize_verified_payment(
                payment.pk, authority=payment.authority, verification=verification
            )
            send.assert_not_called()
        assert len(callbacks) == 1
        callbacks[0]()

    order.refresh_from_db()
    assert order.status == Order.Status.PAID
    send.assert_called_once()
    assert send.call_args.kwargs["token2"] == (
        "پرداخت با موفقیت انجام شد و سفارش در انتظار تایید است"
    )


def test_rolled_back_payment_finalization_never_sends_sms(
    customer, order, product, settings
):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    OrderItem.objects.create(
        order=order,
        product=product,
        product_name=product.name,
        product_price=1000,
        quantity=1,
        line_total=1000,
    )
    payment = Payment.objects.create(
        user=customer,
        order=order,
        amount=order.total_amount,
        authority="D" * 36,
    )
    verification = PaymentVerificationResult(
        code=100,
        message="Verified",
        ref_id="123456789",
        card_pan="",
        card_hash="",
        fee=0,
        fee_type="Merchant",
        gateway_response={},
    )
    with patch("accounts.services.send_transactional_sms_template") as send:
        with pytest.raises(RuntimeError, match="rollback payment finalization"):
            with transaction.atomic():
                finalize_verified_payment(
                    payment.pk,
                    authority=payment.authority,
                    verification=verification,
                )
                raise RuntimeError("rollback payment finalization")

    order.refresh_from_db()
    payment.refresh_from_db()
    assert order.status == Order.Status.PENDING
    assert payment.status == Payment.Status.PENDING
    send.assert_not_called()


def test_payment_failure_does_not_notify(order, settings):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    payment = Payment.objects.create(
        user=order.user,
        order=order,
        amount=order.total_amount,
        authority="B" * 36,
    )
    with patch("accounts.services.send_transactional_sms_template") as send:
        record_failed_callback(payment.pk, callback_status="NOK")
    send.assert_not_called()


def test_notification_failure_does_not_roll_back_admin_status(order, staff, settings):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    order.status = Order.Status.PAID
    order.save(update_fields=("status",))
    with patch(
        "accounts.services.send_transactional_sms_template",
        side_effect=RuntimeError("synthetic delivery failure"),
    ):
        with TestCase.captureOnCommitCallbacks(execute=True):
            run_action("mark_as_processing", staff, Order.objects.filter(pk=order.pk))

    order.refresh_from_db()
    assert order.status == Order.Status.PROCESSING


def test_paid_notification_failure_does_not_roll_back_payment(
    customer, order, product, settings
):
    settings.KAVENEGAR_ORDER_STATUS_TEMPLATE = "synthetic-order-template"
    OrderItem.objects.create(
        order=order,
        product=product,
        product_name=product.name,
        product_price=1000,
        quantity=1,
        line_total=1000,
    )
    payment = Payment.objects.create(
        user=customer, order=order, amount=order.total_amount, authority="C" * 36
    )
    verification = PaymentVerificationResult(
        code=100,
        message="Verified",
        ref_id="123456789",
        card_pan="",
        card_hash="",
        fee=0,
        fee_type="Merchant",
        gateway_response={},
    )
    with patch(
        "accounts.services.send_transactional_sms_template",
        side_effect=RuntimeError("synthetic delivery failure"),
    ):
        with TestCase.captureOnCommitCallbacks(execute=True):
            finalize_verified_payment(
                payment.pk, authority=payment.authority, verification=verification
            )

    payment.refresh_from_db()
    order.refresh_from_db()
    assert payment.status == Payment.Status.PAID
    assert order.status == Order.Status.PAID
