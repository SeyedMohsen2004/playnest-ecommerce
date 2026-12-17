from django.urls import path

from payments.views import (
    PaymentRequestView,
    PaymentOptionsView,
    PaymentVerifyView,
    ZarinPalCallbackView,
    TorobPayCallbackView,
)

app_name = "payments"

urlpatterns = [
    path("request/", PaymentRequestView.as_view(), name="request"),
    path("options/", PaymentOptionsView.as_view(), name="options"),
    path("verify/", PaymentVerifyView.as_view(), name="verify"),
    path(
        "zarinpal/callback/",
        ZarinPalCallbackView.as_view(),
        name="zarinpal-callback",
    ),
    path(
        "torobpay/callback/", TorobPayCallbackView.as_view(), name="torobpay-callback"
    ),
]
