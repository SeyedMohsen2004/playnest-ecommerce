import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
import requests
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.test import Client, override_settings, RequestFactory
from django.urls import reverse
from django.utils import timezone
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken

from accounts.models import PhoneOTP, User
from accounts.services import (
    SMSDeliveryError,
    VerificationStatus,
    _complete_otp_delivery,
    _complete_password_reset_delivery,
    consume_public_otp_ip_throttle,
    request_client_ip,
    reset_password_with_otp,
    verify_registration_otp,
)

pytestmark = pytest.mark.django_db

PHONE = "09123456789"
PASSWORD = "StrongPassword!42"
OTP_CODE = "123456"


def payload(phone=PHONE):
    return {
        "phone_number": phone,
        "first_name": "Play",
        "last_name": "Tester",
        "email": "tester@example.com",
        "password": PASSWORD,
        "password_confirm": PASSWORD,
    }


def verified_user(phone=PHONE):
    return User.objects.create_user(
        phone_number=phone,
        password=PASSWORD,
        first_name="Play",
        last_name="Tester",
        is_active=True,
        is_phone_verified=True,
    )


def test_registration_stays_pending_until_latest_otp_is_verified(client):
    with (
        patch("accounts.services.generate_otp_code", return_value="123456"),
        patch("accounts.services.send_sms_otp"),
    ):
        response = client.post(
            reverse("accounts:register"), payload(), content_type="application/json"
        )
    assert response.status_code == 202
    user = User.objects.get(phone_number=PHONE)
    assert not user.is_active and not user.is_phone_verified
    assert settings.REFRESH_COOKIE_NAME not in response.cookies
    verified = client.post(
        reverse("accounts:register-verify"),
        {"phone_number": PHONE, "code": "123456"},
        content_type="application/json",
    )
    assert verified.status_code == 200
    user.refresh_from_db()
    assert user.is_active and user.is_phone_verified


PERSIAN_DIGITS_PHONE = "09\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6\u06f7\u06f8\u06f9"
PERSIAN_DIGITS_CODE = "\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6"


def test_registration_rejects_non_ascii_digit_phone_numbers(client):
    with (
        patch("accounts.services.generate_otp_code", return_value="123456"),
        patch("accounts.services.send_sms_otp") as delivery,
    ):
        response = client.post(
            reverse("accounts:register"),
            payload(PERSIAN_DIGITS_PHONE),
            content_type="application/json",
        )

    assert response.status_code == 400
    assert not User.objects.filter(phone_number=PERSIAN_DIGITS_PHONE).exists()
    assert not PhoneOTP.objects.filter(phone_number=PERSIAN_DIGITS_PHONE).exists()
    delivery.assert_not_called()


def test_register_verification_rejects_non_ascii_digit_codes(client):
    user = User.objects.create_user(phone_number=PHONE, password=PASSWORD)
    now = timezone.now()
    otp = PhoneOTP.objects.create(
        user=user,
        phone_number=PHONE,
        purpose=PhoneOTP.Purpose.REGISTER,
        code_hash=make_password("123456"),
        pending_first_name="Play",
        pending_last_name="Tester",
        pending_password_hash=user.password,
        delivery_status=PhoneOTP.DeliveryStatus.SENT,
        sent_at=now,
        expires_at=now + timedelta(minutes=2),
    )

    response = client.post(
        reverse("accounts:register-verify"),
        {"phone_number": PHONE, "code": PERSIAN_DIGITS_CODE},
        content_type="application/json",
    )

    assert response.status_code == 400
    otp.refresh_from_db()
    assert otp.is_used is False
    assert otp.failed_attempts == 0


def test_password_reset_confirmation_rejects_non_ascii_digit_codes(client):
    user = verified_user()
    now = timezone.now()
    otp = PhoneOTP.objects.create(
        user=user,
        phone_number=PHONE,
        purpose=PhoneOTP.Purpose.PASSWORD_RESET,
        code_hash=make_password("123456"),
        delivery_status=PhoneOTP.DeliveryStatus.SENT,
        sent_at=now,
        expires_at=now + timedelta(minutes=2),
    )

    response = client.post(
        reverse("accounts:password-reset-confirm"),
        {
            "phone_number": PHONE,
            "code": PERSIAN_DIGITS_CODE,
            "new_password": "NewStrongPassword!42",
            "password_confirm": "NewStrongPassword!42",
        },
        content_type="application/json",
    )

    assert response.status_code == 400
    user.refresh_from_db()
    assert user.check_password(PASSWORD)
    otp.refresh_from_db()
    assert otp.is_used is False
    assert otp.failed_attempts == 0


@override_settings(
    DEBUG=True,
    SMS_MOCK_ALLOWED=True,
    SMS_PROVIDER="local-mock",
)
def test_local_mock_registration_never_exposes_otp_in_public_response(client, caplog):
    with (
        patch("accounts.services.generate_otp_code", return_value="123456"),
        patch("accounts.services.requests.post") as post,
    ):
        response = client.post(
            reverse("accounts:register"), payload(), content_type="application/json"
        )

    assert response.status_code == 202
    body = response.json()
    assert OTP_CODE not in str(body)
    assert not {"code", "otp", "access", "refresh"} & set(body)
    assert OTP_CODE in caplog.text
    assert PHONE not in caplog.text
    post.assert_not_called()

    verified = client.post(
        reverse("accounts:register-verify"),
        {"phone_number": PHONE, "code": OTP_CODE},
        content_type="application/json",
    )
    assert verified.status_code == 200
    user = User.objects.get(phone_number=PHONE)
    assert user.is_active and user.is_phone_verified


def test_password_reset_request_is_generic_for_unknown_phone(client):
    verified_user()
    with patch("accounts.services.send_sms_otp") as delivery:
        known = client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
        )
    unknown = client.post(
        reverse("accounts:password-reset"),
        {"phone_number": "09987654321"},
        content_type="application/json",
    )
    assert known.status_code == unknown.status_code == 202
    assert known.json()["message"] == unknown.json()["message"]
    delivery.assert_called_once()


def test_password_reset_changes_password_and_revokes_refresh_sessions(client):
    user = verified_user()
    refresh = RefreshToken.for_user(user)
    with (
        patch("accounts.services.send_sms_otp"),
        patch("accounts.services.generate_otp_code", return_value="654321"),
    ):
        request = client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
        )
    assert request.status_code == 202
    confirm = client.post(
        reverse("accounts:password-reset-confirm"),
        {
            "phone_number": PHONE,
            "code": "654321",
            "new_password": "NewStrongPassword!42",
            "password_confirm": "NewStrongPassword!42",
        },
        content_type="application/json",
    )
    assert confirm.status_code == 200
    user.refresh_from_db()
    assert user.check_password("NewStrongPassword!42")
    assert BlacklistedToken.objects.filter(token__jti=refresh["jti"]).exists()


@override_settings(
    DEBUG=True,
    SMS_MOCK_ALLOWED=True,
    SMS_PROVIDER="local-mock",
)
def test_local_mock_password_reset_keeps_generic_response_without_otp(client, caplog):
    verified_user()
    with (
        patch("accounts.services.generate_otp_code", return_value="654321"),
        patch("accounts.services.requests.post") as post,
    ):
        request = client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
        )

    assert request.status_code == 202
    body = request.json()
    assert "654321" not in str(body)
    assert not {"code", "otp", "access", "refresh"} & set(body)
    assert "654321" in caplog.text
    assert PHONE not in caplog.text
    post.assert_not_called()

    confirm = client.post(
        reverse("accounts:password-reset-confirm"),
        {
            "phone_number": PHONE,
            "code": "654321",
            "new_password": "NewStrongPassword!42",
            "password_confirm": "NewStrongPassword!42",
        },
        content_type="application/json",
    )
    assert confirm.status_code == 200
    assert User.objects.get(phone_number=PHONE).check_password("NewStrongPassword!42")


def test_password_reset_invalid_code_is_one_time_and_locked(client):
    user = verified_user()
    now = timezone.now()
    PhoneOTP.objects.create(
        user=user,
        phone_number=PHONE,
        purpose=PhoneOTP.Purpose.PASSWORD_RESET,
        code_hash=make_password("123456"),
        delivery_status=PhoneOTP.DeliveryStatus.SENT,
        sent_at=now,
        expires_at=now + timedelta(minutes=2),
    )
    response = client.post(
        reverse("accounts:password-reset-confirm"),
        {
            "phone_number": PHONE,
            "code": "000000",
            "new_password": "NewStrongPassword!42",
            "password_confirm": "NewStrongPassword!42",
        },
        content_type="application/json",
    )
    assert response.status_code == 400
    assert user.check_password(PASSWORD)


def test_password_reset_provider_failure_keeps_generic_response(client):
    verified_user()
    with patch(
        "accounts.services.send_sms_otp",
        side_effect=SMSDeliveryError("provider failure"),
    ):
        response = client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
        )
    assert response.status_code == 202
    assert "provider" not in response.content.decode().lower()


def test_password_reset_phone_limit_is_not_account_enumerable(client):
    verified_user()
    with (
        override_settings(OTP_MAX_SENDS_PER_WINDOW=1),
        patch("accounts.services.send_sms_otp"),
    ):
        first = client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
        )
        limited_known = client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
        )
        unknown = client.post(
            reverse("accounts:password-reset"),
            {"phone_number": "09987654321"},
            content_type="application/json",
        )
    assert first.status_code == limited_known.status_code == unknown.status_code == 202
    assert limited_known.json() == unknown.json()


def test_password_validation_failure_does_not_consume_reset_otp(client):
    verified_user()
    with (
        patch("accounts.services.send_sms_otp"),
        patch("accounts.services.generate_otp_code", return_value="654321"),
    ):
        client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
        )
    response = client.post(
        reverse("accounts:password-reset-confirm"),
        {
            "phone_number": PHONE,
            "code": "654321",
            "new_password": "short",
            "password_confirm": "short",
        },
        content_type="application/json",
    )
    assert response.status_code == 400
    otp = PhoneOTP.objects.get(
        phone_number=PHONE, purpose=PhoneOTP.Purpose.PASSWORD_RESET
    )
    assert otp.is_used is False


def test_spoofed_forwarded_for_does_not_bypass_ip_throttle():
    factory = RequestFactory()
    first = factory.post("/", REMOTE_ADDR="10.0.0.5", HTTP_X_FORWARDED_FOR="1.1.1.1")
    second = factory.post("/", REMOTE_ADDR="10.0.0.5", HTTP_X_FORWARDED_FOR="2.2.2.2")
    with override_settings(OTP_IP_MAX_ATTEMPTS=2):
        assert consume_public_otp_ip_throttle(first) is None
        assert consume_public_otp_ip_throttle(second) is None
        assert consume_public_otp_ip_throttle(second) is not None


def test_malformed_forwarded_for_is_ignored_and_does_not_bypass_ip_throttle():
    factory = RequestFactory()
    malformed = factory.post(
        "/",
        REMOTE_ADDR="10.0.0.5",
        HTTP_X_FORWARDED_FOR="not-an-ip, 8.8.8.8",
    )
    valid = factory.post("/", REMOTE_ADDR="10.0.0.5", HTTP_X_FORWARDED_FOR="8.8.8.8")

    assert request_client_ip(malformed) == "10.0.0.5"
    assert request_client_ip(valid) == "10.0.0.5"

    with override_settings(OTP_IP_MAX_ATTEMPTS=2):
        assert consume_public_otp_ip_throttle(malformed) is None
        assert consume_public_otp_ip_throttle(valid) is None
        assert consume_public_otp_ip_throttle(valid) is not None


@override_settings(
    CSRF_TRUSTED_ORIGINS=["http://localhost:3000"],
    OTP_RESEND_COOLDOWN_SECONDS=1,
)
def test_password_reset_requires_csrf_origin_and_header():
    user = verified_user()
    now = timezone.now()
    PhoneOTP.objects.create(
        user=user,
        phone_number=PHONE,
        purpose=PhoneOTP.Purpose.PASSWORD_RESET,
        code_hash=make_password("123456"),
        delivery_status=PhoneOTP.DeliveryStatus.SENT,
        sent_at=now,
        expires_at=now + timedelta(minutes=2),
    )
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_token = csrf_client.get(reverse("accounts:csrf")).json()["csrf_token"]
    trusted_origin = "http://localhost:3000"

    assert (
        csrf_client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
            HTTP_ORIGIN=trusted_origin,
        ).status_code
        == 403
    )
    assert (
        csrf_client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
            HTTP_ORIGIN="https://attacker.example",
            HTTP_X_CSRFTOKEN=csrf_token,
        ).status_code
        == 403
    )
    with patch("accounts.services.send_sms_otp"):
        accepted = csrf_client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
            HTTP_ORIGIN=trusted_origin,
            HTTP_X_CSRFTOKEN=csrf_token,
        )
    assert accepted.status_code == 202

    confirm_body = {
        "phone_number": PHONE,
        "code": "123456",
        "new_password": "NewStrongPassword!42",
        "password_confirm": "NewStrongPassword!42",
    }
    assert (
        csrf_client.post(
            reverse("accounts:password-reset-confirm"),
            confirm_body,
            content_type="application/json",
            HTTP_ORIGIN=trusted_origin,
        ).status_code
        == 403
    )
    confirmed = csrf_client.post(
        reverse("accounts:password-reset-confirm"),
        confirm_body,
        content_type="application/json",
        HTTP_ORIGIN=trusted_origin,
        HTTP_X_CSRFTOKEN=csrf_token,
    )
    assert confirmed.status_code == 200
    user.refresh_from_db()
    assert user.check_password("NewStrongPassword!42")


@override_settings(
    SMS_PROVIDER="kavenegar",
    KAVENEGAR_API_KEY="synthetic-api-key",
    KAVENEGAR_SENDER="synthetic-sender",
    KAVENEGAR_VERIFY_TEMPLATE="playnest-otp",
)
def test_kavenegar_timeout_leaves_registration_otp_unusable(client, caplog):
    with (
        patch("accounts.services.generate_otp_code", return_value="123456"),
        patch(
            "accounts.services.requests.post",
            side_effect=requests.Timeout("timed out"),
        ) as post,
    ):
        response = client.post(
            reverse("accounts:register"), payload(), content_type="application/json"
        )

    assert response.status_code == 503
    assert post.call_args.kwargs["timeout"] == settings.SMS_PROVIDER_TIMEOUT_SECONDS
    otp = PhoneOTP.objects.get(phone_number=PHONE)
    assert otp.delivery_status == PhoneOTP.DeliveryStatus.UNCERTAIN
    assert otp.invalidated_at is not None
    assert otp.sent_at is None
    assert (
        verify_registration_otp(PHONE, "123456").status is VerificationStatus.INVALID
    )
    assert "123456" not in caplog.text
    assert "synthetic-api-key" not in caplog.text


@pytest.mark.parametrize(
    "provider_error",
    [
        requests.Timeout("timed out"),
        requests.ConnectionError("connection reset by provider"),
    ],
    ids=["timeout", "transport"],
)
@override_settings(
    SMS_PROVIDER="kavenegar",
    KAVENEGAR_API_KEY="synthetic-api-key",
    KAVENEGAR_SENDER="synthetic-sender",
    KAVENEGAR_VERIFY_TEMPLATE="playnest-otp",
)
def test_password_reset_uncertain_delivery_is_generic_and_otp_unusable(
    client, caplog, provider_error
):
    caplog.set_level(logging.DEBUG)
    user = verified_user()
    replacement_password = "ReplacementPassword!99"
    unknown_phone = "09987654321"

    with (
        patch("accounts.services.generate_otp_code", return_value="654321"),
        patch(
            "accounts.services.requests.post", side_effect=provider_error
        ) as post,
    ):
        known = client.post(
            reverse("accounts:password-reset"),
            {"phone_number": PHONE},
            content_type="application/json",
        )
    unknown = client.post(
        reverse("accounts:password-reset"),
        {"phone_number": unknown_phone},
        content_type="application/json",
    )

    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert post.call_args.kwargs["timeout"] == settings.SMS_PROVIDER_TIMEOUT_SECONDS
    assert not PhoneOTP.objects.filter(phone_number=unknown_phone).exists()

    otp = PhoneOTP.objects.get(
        phone_number=PHONE, purpose=PhoneOTP.Purpose.PASSWORD_RESET
    )
    assert otp.delivery_status == PhoneOTP.DeliveryStatus.UNCERTAIN
    assert otp.invalidated_at is not None
    assert otp.sent_at is None
    assert otp.is_used is False
    assert not PhoneOTP.objects.filter(
        phone_number=PHONE,
        purpose=PhoneOTP.Purpose.PASSWORD_RESET,
        delivery_status=PhoneOTP.DeliveryStatus.SENT,
        invalidated_at__isnull=True,
    ).exists()
    assert (
        reset_password_with_otp(PHONE, "654321", replacement_password).status
        is VerificationStatus.INVALID
    )
    user.refresh_from_db()
    assert user.check_password(PASSWORD)
    assert not user.check_password(replacement_password)
    assert not BlacklistedToken.objects.exists()

    for value in (
        PHONE,
        "654321",
        "synthetic-api-key",
        "synthetic-sender",
        replacement_password,
        str(provider_error),
    ):
        assert value not in caplog.text


def test_delayed_older_delivery_cannot_supersede_newer_sent_otp():
    user = User.objects.create_user(phone_number=PHONE, password=PASSWORD)
    now = timezone.now()
    older = PhoneOTP.objects.create(
        user=user,
        phone_number=PHONE,
        code_hash=make_password("111111"),
        expires_at=now + timedelta(minutes=2),
    )
    newer = PhoneOTP.objects.create(
        user=user,
        phone_number=PHONE,
        code_hash=make_password("222222"),
        expires_at=now + timedelta(minutes=2),
    )
    PhoneOTP.objects.filter(pk=older.pk).update(created_at=now - timedelta(seconds=2))
    PhoneOTP.objects.filter(pk=newer.pk).update(created_at=now - timedelta(seconds=1))
    assert _complete_otp_delivery(PHONE, newer.pk, PhoneOTP.DeliveryStatus.SENT)
    assert not _complete_otp_delivery(PHONE, older.pk, PhoneOTP.DeliveryStatus.SENT)
    older.refresh_from_db()
    newer.refresh_from_db()
    assert older.delivery_status == PhoneOTP.DeliveryStatus.FAILED
    assert newer.delivery_status == PhoneOTP.DeliveryStatus.SENT


@pytest.mark.parametrize(
    ("purpose", "completion"),
    [
        (PhoneOTP.Purpose.REGISTER, _complete_otp_delivery),
        (PhoneOTP.Purpose.PASSWORD_RESET, _complete_password_reset_delivery),
    ],
)
def test_pending_delivery_completion_marks_otp_sent_without_attribute_error(
    purpose, completion
):
    user = User.objects.create_user(
        phone_number=PHONE,
        password=PASSWORD,
        is_active=purpose == PhoneOTP.Purpose.PASSWORD_RESET,
        is_phone_verified=purpose == PhoneOTP.Purpose.PASSWORD_RESET,
    )
    otp = PhoneOTP.objects.create(
        user=user,
        phone_number=PHONE,
        purpose=purpose,
        code_hash=make_password("123456"),
        expires_at=timezone.now() + timedelta(minutes=2),
    )

    assert completion(PHONE, otp.pk, PhoneOTP.DeliveryStatus.SENT) is True
    otp.refresh_from_db()
    assert otp.delivery_status == PhoneOTP.DeliveryStatus.SENT
    assert otp.invalidated_at is None
    assert otp.sent_at is not None


@pytest.mark.parametrize(
    ("purpose", "completion"),
    [
        (PhoneOTP.Purpose.REGISTER, _complete_otp_delivery),
        (PhoneOTP.Purpose.PASSWORD_RESET, _complete_password_reset_delivery),
    ],
)
@pytest.mark.parametrize(
    "outcome",
    [PhoneOTP.DeliveryStatus.FAILED, PhoneOTP.DeliveryStatus.UNCERTAIN],
)
def test_failed_or_uncertain_delivery_never_creates_a_usable_otp(
    purpose, completion, outcome
):
    user = User.objects.create_user(
        phone_number=PHONE,
        password=PASSWORD,
        is_active=purpose == PhoneOTP.Purpose.PASSWORD_RESET,
        is_phone_verified=purpose == PhoneOTP.Purpose.PASSWORD_RESET,
    )
    otp = PhoneOTP.objects.create(
        user=user,
        phone_number=PHONE,
        purpose=purpose,
        code_hash=make_password("123456"),
        expires_at=timezone.now() + timedelta(minutes=2),
    )

    assert completion(PHONE, otp.pk, outcome) is False
    otp.refresh_from_db()
    assert otp.delivery_status == outcome
    assert otp.invalidated_at is not None


def test_delayed_password_reset_delivery_cannot_supersede_newer_sent_otp():
    user = verified_user()
    now = timezone.now()
    older = PhoneOTP.objects.create(
        user=user,
        phone_number=PHONE,
        purpose=PhoneOTP.Purpose.PASSWORD_RESET,
        code_hash=make_password("111111"),
        expires_at=now + timedelta(minutes=2),
    )
    newer = PhoneOTP.objects.create(
        user=user,
        phone_number=PHONE,
        purpose=PhoneOTP.Purpose.PASSWORD_RESET,
        code_hash=make_password("222222"),
        expires_at=now + timedelta(minutes=2),
    )
    PhoneOTP.objects.filter(pk=older.pk).update(created_at=now - timedelta(seconds=2))
    PhoneOTP.objects.filter(pk=newer.pk).update(created_at=now - timedelta(seconds=1))

    assert _complete_password_reset_delivery(
        PHONE, newer.pk, PhoneOTP.DeliveryStatus.SENT
    )
    assert not _complete_password_reset_delivery(
        PHONE, older.pk, PhoneOTP.DeliveryStatus.SENT
    )
    older.refresh_from_db()
    newer.refresh_from_db()
    assert older.delivery_status == PhoneOTP.DeliveryStatus.FAILED
    assert newer.delivery_status == PhoneOTP.DeliveryStatus.SENT


def test_password_reset_delivery_cannot_complete_otp_owned_by_previous_phone_user():
    original_owner = verified_user()
    now = timezone.now()
    old_otp = PhoneOTP.objects.create(
        user=original_owner,
        phone_number=PHONE,
        purpose=PhoneOTP.Purpose.PASSWORD_RESET,
        code_hash=make_password("123456"),
        expires_at=now + timedelta(minutes=2),
    )
    original_owner.phone_number = "09111111111"
    original_owner.save(update_fields=("phone_number",))
    replacement_owner = verified_user(phone=PHONE)

    assert (
        _complete_password_reset_delivery(
            PHONE, old_otp.pk, PhoneOTP.DeliveryStatus.SENT
        )
        is False
    )
    old_otp.refresh_from_db()
    assert old_otp.user_id == original_owner.pk
    assert old_otp.delivery_status == PhoneOTP.DeliveryStatus.PENDING
    assert old_otp.sent_at is None
    assert old_otp.invalidated_at is None
    assert replacement_owner.pk != original_owner.pk


@override_settings(OTP_IP_MAX_ATTEMPTS=1)
def test_registration_verification_is_blocked_by_ip_throttle(client):
    user = User.objects.create_user(
        phone_number=PHONE,
        password=PASSWORD,
        is_active=False,
        is_phone_verified=False,
    )

    request = RequestFactory().post("/", REMOTE_ADDR="10.0.0.5")
    assert consume_public_otp_ip_throttle(request) is None

    with patch("accounts.views.verify_registration_otp") as verify:
        response = client.post(
            reverse("accounts:register-verify"),
            {"phone_number": PHONE, "code": OTP_CODE},
            REMOTE_ADDR="10.0.0.5",
            content_type="application/json",
        )

    assert response.status_code == 429
    verify.assert_not_called()

    user.refresh_from_db()
    assert not user.is_active
    assert not user.is_phone_verified


@override_settings(OTP_IP_MAX_ATTEMPTS=1)
def test_password_reset_confirmation_is_blocked_by_ip_throttle(client):
    user = verified_user()
    original_password = user.password

    request = RequestFactory().post("/", REMOTE_ADDR="10.0.0.6")
    assert consume_public_otp_ip_throttle(request) is None

    with patch("accounts.views.reset_password_with_otp") as reset:
        response = client.post(
            reverse("accounts:password-reset-confirm"),
            {
                "phone_number": PHONE,
                "code": OTP_CODE,
                "new_password": "NewStrongPassword!42",
                "password_confirm": "NewStrongPassword!42",
            },
            REMOTE_ADDR="10.0.0.6",
            content_type="application/json",
        )

    assert response.status_code == 429
    reset.assert_not_called()

    user.refresh_from_db()
    assert user.password == original_password
