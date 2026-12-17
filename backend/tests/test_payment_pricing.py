import pytest
from django.core.exceptions import ValidationError

from payments.models import Payment, PaymentSettings
from payments.pricing import calculate_payment_quote

pytestmark = pytest.mark.django_db


@pytest.fixture
def order(db):
    from accounts.models import User
    from orders.models import Order

    user = User.objects.create_user(
        phone_number="09120000001", password="StrongPass!42"
    )
    return Order.objects.create(
        user=user,
        subtotal_amount=200_000,
        discount_amount=5_000,
        shipping_cost=50_000,
        total_amount=245_000,
        shipping_address="Some street",
        postal_code="1234567890",
        recipient_name="Buyer Name",
        recipient_phone=user.phone_number,
    )


def test_payment_settings_default_is_zero():
    assert PaymentSettings.load().online_discount_percentage == 0


@pytest.mark.parametrize(
    ("percentage", "expected_discount", "expected_total"),
    (
        (0, 0, 245_000),
        (1, 1_950, 243_050),
        (10, 19_500, 225_500),
        (100, 195_000, 50_000),
    ),
)
def test_online_discount_applies_after_coupon_and_excludes_shipping(
    order, percentage, expected_discount, expected_total
):
    quote = calculate_payment_quote(
        order, Payment.Gateway.ZARINPAL, percentage=percentage
    )
    assert quote.online_discount_amount == expected_discount
    assert quote.shipping_amount == 50_000
    assert quote.total_amount == expected_total


def test_torobpay_never_receives_online_discount(order):
    quote = calculate_payment_quote(order, Payment.Gateway.TOROBPAY, percentage=20)
    assert quote.online_discount_percentage == 0
    assert quote.online_discount_amount == 0
    assert quote.total_amount == 245_000


@pytest.mark.parametrize("percentage", (-1, 101))
def test_invalid_percentage_is_rejected(order, percentage):
    with pytest.raises(ValidationError):
        calculate_payment_quote(order, Payment.Gateway.ZARINPAL, percentage=percentage)


def test_discount_rounds_half_up_in_integer_toman(order):
    order.subtotal_amount = 205
    order.discount_amount = 10
    order.shipping_cost = 50
    quote = calculate_payment_quote(order, Payment.Gateway.ZARINPAL, percentage=1)
    assert quote.online_discount_amount == 2
    assert quote.total_amount == 243
