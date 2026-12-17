from dataclasses import dataclass

from django.core.exceptions import ValidationError

from payments.models import Payment, PaymentSettings


@dataclass(frozen=True)
class PaymentQuote:
    gateway: str
    subtotal_amount: int
    coupon_discount_amount: int
    products_after_coupon: int
    online_discount_percentage: int
    online_discount_amount: int
    shipping_amount: int
    total_amount: int


def calculate_payment_quote(order, gateway, *, percentage=None, for_update=False):
    if gateway not in Payment.Gateway.values:
        raise ValidationError({"gateway": "درگاه پرداخت معتبر نیست."})
    if percentage is None:
        percentage = PaymentSettings.load(
            for_update=for_update
        ).online_discount_percentage
    if not 0 <= percentage <= 100:
        raise ValidationError({"percentage": "درصد تخفیف باید بین صفر تا صد باشد."})

    products_after_coupon = max(0, order.subtotal_amount - order.discount_amount)
    online_percentage = percentage if gateway == Payment.Gateway.ZARINPAL else 0
    # Integer minor units, rounded half up without floating point arithmetic.
    online_discount = (products_after_coupon * online_percentage + 50) // 100
    online_discount = min(products_after_coupon, online_discount)
    total = max(
        0,
        products_after_coupon - online_discount + order.shipping_cost,
    )
    return PaymentQuote(
        gateway=gateway,
        subtotal_amount=order.subtotal_amount,
        coupon_discount_amount=order.discount_amount,
        products_after_coupon=products_after_coupon,
        online_discount_percentage=online_percentage,
        online_discount_amount=online_discount,
        shipping_amount=order.shipping_cost,
        total_amount=total,
    )
