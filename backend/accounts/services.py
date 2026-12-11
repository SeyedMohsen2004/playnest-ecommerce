import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from hashlib import sha256
from hmac import new as hmac_new
from urllib.parse import quote

import requests
from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth import password_validation
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ImproperlyConfigured
from django.db import models, transaction
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from accounts.models import LoginThrottle, PhoneOTP, User

logger = logging.getLogger(__name__)


class SMSDeliveryError(RuntimeError):
    """Raised when an SMS provider cannot deliver an OTP."""


def generate_otp_code():
    return f"{secrets.randbelow(1_000_000):06d}"


KAVENEGAR_BASE_URL = "https://api.kavenegar.com/v1"


def _kavenegar_request(action, method, params):
    api_key = quote(settings.KAVENEGAR_API_KEY, safe="")
    url = f"{KAVENEGAR_BASE_URL}/{api_key}/{action}/{method}.json"
    response = requests.post(
        url,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "charset": "utf-8",
        },
        data=params,
        timeout=settings.SMS_PROVIDER_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise SMSDeliveryError("SMS provider returned an invalid response.") from exc
    if not isinstance(payload, dict):
        raise SMSDeliveryError("SMS provider returned an invalid response.")
    result = payload.get("return")
    if not isinstance(result, dict) or result.get("status") != 200:
        raise SMSDeliveryError("SMS provider rejected OTP delivery.")
    return payload.get("entries")


def _send_kavenegar_otp(phone_number, code):
    if not settings.KAVENEGAR_API_KEY:
        raise ImproperlyConfigured(
            "KAVENEGAR_API_KEY is required when SMS_PROVIDER is 'kavenegar'."
        )

    if not settings.KAVENEGAR_VERIFY_TEMPLATE and not settings.KAVENEGAR_SENDER:
        raise ImproperlyConfigured(
            "KAVENEGAR_SENDER is required when no KAVENEGAR_VERIFY_TEMPLATE is set."
        )

    transport_failed = False
    try:
        if settings.KAVENEGAR_VERIFY_TEMPLATE:
            return _kavenegar_request(
                "verify",
                "lookup",
                {
                    "receptor": phone_number,
                    "token": code,
                    "template": settings.KAVENEGAR_VERIFY_TEMPLATE,
                },
            )

        return _kavenegar_request(
            "sms",
            "send",
            {
                "sender": settings.KAVENEGAR_SENDER,
                "receptor": phone_number,
                "message": f"IpakToys verification code: {code}",
            },
        )
    except SMSDeliveryError:
        logger.error("Kavenegar failed to deliver an OTP.")
        raise
    except requests.RequestException:
        logger.error("Kavenegar failed to deliver an OTP.")
        # The request URL contains the API key; keep details out of logs/errors.
        transport_failed = True
    if transport_failed:
        raise SMSDeliveryError("The SMS provider could not deliver the OTP.") from None


def send_sms_otp(phone_number, code):
    provider = settings.SMS_PROVIDER

    if provider == "local-mock":
        if not settings.DEBUG or not settings.SMS_MOCK_ALLOWED:
            raise ImproperlyConfigured(
                "The local-mock SMS provider requires DEBUG=True "
                "and SMS_MOCK_ALLOWED=True."
            )

        # Keep verification codes out of logs, including in local development.
        return None

    if provider == "console":
        if not settings.SMS_CONSOLE_ALLOWED:
            raise ImproperlyConfigured(
                "The console SMS provider is disabled outside explicit development "
                "or test configuration."
            )
        raise SMSDeliveryError(
            "The console SMS provider does not deliver verification codes."
        )

    if provider == "kavenegar":
        return _send_kavenegar_otp(phone_number, code)

    raise ImproperlyConfigured(
        f"Unsupported SMS_PROVIDER '{provider}'. "
        "Use 'console', 'local-mock' or 'kavenegar'."
    )


def send_transactional_sms_template(
    phone_number, template, *, token, token10, token20
):
    """Send a Kavenegar lookup template with three application supplied tokens."""
    if not template:
        raise ImproperlyConfigured(
            "A Kavenegar transactional SMS template is required."
        )
    provider = settings.SMS_PROVIDER
    if provider == "local-mock":
        if not settings.DEBUG or not settings.SMS_MOCK_ALLOWED:
            raise ImproperlyConfigured(
                "The local-mock SMS provider requires DEBUG=True "
                "and SMS_MOCK_ALLOWED=True."
            )
        return None
    if provider == "console":
        if not settings.SMS_CONSOLE_ALLOWED:
            raise ImproperlyConfigured(
                "The console SMS provider is disabled outside explicit development "
                "or test configuration."
            )
        raise SMSDeliveryError("The console SMS provider does not deliver messages.")
    if provider != "kavenegar":
        raise ImproperlyConfigured(
            f"Unsupported SMS_PROVIDER '{provider}'. "
            "Use 'console', 'local-mock' or 'kavenegar'."
        )
    if not settings.KAVENEGAR_API_KEY:
        raise ImproperlyConfigured(
            "KAVENEGAR_API_KEY is required when SMS_PROVIDER is 'kavenegar'."
        )

    try:
        return _kavenegar_request(
            "verify",
            "lookup",
            {
                "receptor": phone_number,
                "token": token,
                "token10": token10,
                "token20": token20,
                "template": template,
            },
        )
    except SMSDeliveryError:
        logger.error("Kavenegar failed to deliver a transactional SMS.")
        raise
    except requests.RequestException:
        logger.error("Kavenegar failed to deliver a transactional SMS.")
        raise SMSDeliveryError(
            "The SMS provider could not deliver the message."
        ) from None


class OTPPolicyError(RuntimeError):
    pass


class RegistrationUnavailable(OTPPolicyError):
    pass


class OTPDeliveryUnavailable(OTPPolicyError):
    pass


class OTPRateLimited(OTPPolicyError):
    def __init__(self, retry_after):
        super().__init__("OTP issuance is temporarily unavailable.")
        self.retry_after = max(1, int(retry_after))


class PasswordResetUnavailable(OTPPolicyError):
    pass


class VerificationStatus(Enum):
    VERIFIED = "verified"
    INVALID = "invalid"


@dataclass(frozen=True)
class VerificationResult:
    status: VerificationStatus
    user: User | None = None


def _seconds_remaining(moment):
    return max(1, int((moment - timezone.now()).total_seconds()) + 1)


def _get_or_create_pending_user(phone_number):
    User.objects.get_or_create(
        phone_number=phone_number,
        defaults={
            "first_name": "",
            "last_name": "",
            "email": "",
            "password": make_password(None),
            "is_active": False,
            "is_phone_verified": False,
        },
    )


def _snapshot_from_registration_data(registration_data):
    return {
        "pending_first_name": registration_data["first_name"],
        "pending_last_name": registration_data["last_name"],
        "pending_email": registration_data.get("email", ""),
        "pending_password_hash": make_password(registration_data["password"]),
    }


def _latest_registration_snapshot(user):
    source = (
        PhoneOTP.objects.filter(
            user=user,
            phone_number=user.phone_number,
            purpose=PhoneOTP.Purpose.REGISTER,
        )
        .exclude(pending_password_hash="")
        .order_by("-created_at", "-pk")
        .first()
    )
    if source is None:
        raise RegistrationUnavailable("A pending registration is required.")
    return {
        "pending_first_name": source.pending_first_name,
        "pending_last_name": source.pending_last_name,
        "pending_email": source.pending_email,
        "pending_password_hash": source.pending_password_hash,
    }


def _prepare_registration_otp(phone_number, registration_data=None):
    if registration_data:
        _get_or_create_pending_user(phone_number)

    with transaction.atomic():
        try:
            user = User.objects.select_for_update().get(phone_number=phone_number)
        except User.DoesNotExist as exc:
            raise RegistrationUnavailable(
                "A pending registration is required."
            ) from exc

        if user.is_phone_verified:
            raise RegistrationUnavailable("Registration cannot update this account.")

        now = timezone.now()
        window_start = now - timedelta(seconds=settings.OTP_SEND_WINDOW_SECONDS)
        recent_otps = PhoneOTP.objects.filter(
            phone_number=phone_number,
            purpose=PhoneOTP.Purpose.REGISTER,
            created_at__gte=window_start,
        )
        if recent_otps.count() >= settings.OTP_MAX_SENDS_PER_WINDOW:
            oldest = recent_otps.order_by("created_at").first()
            retry_at = oldest.created_at + timedelta(
                seconds=settings.OTP_SEND_WINDOW_SECONDS
            )
            raise OTPRateLimited(_seconds_remaining(retry_at))

        latest = recent_otps.order_by("-created_at", "-pk").first()
        if latest:
            retry_at = latest.created_at + timedelta(
                seconds=settings.OTP_RESEND_COOLDOWN_SECONDS
            )
            if retry_at > now:
                raise OTPRateLimited(_seconds_remaining(retry_at))

        snapshot = (
            _snapshot_from_registration_data(registration_data)
            if registration_data
            else _latest_registration_snapshot(user)
        )
        code = generate_otp_code()
        otp = PhoneOTP.objects.create(
            user=user,
            phone_number=phone_number,
            code_hash=make_password(code),
            expires_at=now + timedelta(seconds=settings.OTP_EXPIRY_SECONDS),
            **snapshot,
        )
        return otp.pk, code


def _complete_otp_delivery(phone_number, otp_id, delivery_status):
    with transaction.atomic():
        user = (
            User.objects.select_for_update().filter(phone_number=phone_number).first()
        )
        if user is None:
            return False

        otp = (
            PhoneOTP.objects.select_for_update()
            .filter(
                pk=otp_id,
                user=user,
                phone_number=phone_number,
                purpose=PhoneOTP.Purpose.REGISTER,
            )
            .first()
        )
        if otp is None or otp.delivery_status != PhoneOTP.DeliveryStatus.PENDING:
            return False

        now = timezone.now()
        if delivery_status != PhoneOTP.DeliveryStatus.SENT:
            otp.delivery_status = delivery_status
            otp.invalidated_at = now
            otp.save(update_fields=("delivery_status", "invalidated_at"))
            return False

        if user.is_phone_verified:
            otp.delivery_status = PhoneOTP.DeliveryStatus.FAILED
            otp.invalidated_at = now
            otp.save(update_fields=("delivery_status", "invalidated_at"))
            return False

        active_sent_otps = (
            PhoneOTP.objects.select_for_update()
            .filter(
                user=user,
                phone_number=phone_number,
                purpose=PhoneOTP.Purpose.REGISTER,
                delivery_status=PhoneOTP.DeliveryStatus.SENT,
                invalidated_at__isnull=True,
            )
            .exclude(pk=otp.pk)
        )
        newer_sent = active_sent_otps.filter(
            models.Q(created_at__gt=otp.created_at)
            | models.Q(created_at=otp.created_at, pk__gt=otp.pk)
        ).exists()
        delivered_after_candidate = active_sent_otps.filter(
            sent_at__gte=otp.created_at
        ).exists()
        if otp.invalidated_at is not None or newer_sent or delivered_after_candidate:
            otp.delivery_status = PhoneOTP.DeliveryStatus.FAILED
            otp.invalidated_at = otp.invalidated_at or now
            otp.save(update_fields=("delivery_status", "invalidated_at"))
            return False

        PhoneOTP.objects.select_for_update().filter(
            user=user,
            phone_number=phone_number,
            purpose=PhoneOTP.Purpose.REGISTER,
            delivery_status=PhoneOTP.DeliveryStatus.SENT,
            is_used=False,
            invalidated_at__isnull=True,
        ).exclude(pk=otp.pk).update(invalidated_at=now)
        otp.delivery_status = PhoneOTP.DeliveryStatus.SENT
        otp.sent_at = now
        otp.expires_at = now + timedelta(seconds=settings.OTP_EXPIRY_SECONDS)
        otp.save(update_fields=("delivery_status", "sent_at", "expires_at"))
        return True


def _issue_otp(phone_number, registration_data=None):
    otp_id, code = _prepare_registration_otp(phone_number, registration_data)
    try:
        send_sms_otp(phone_number, code)
    except SMSDeliveryError:
        _complete_otp_delivery(
            phone_number,
            otp_id,
            PhoneOTP.DeliveryStatus.UNCERTAIN,
        )
        raise OTPDeliveryUnavailable("OTP delivery could not be confirmed.")
    except ImproperlyConfigured as exc:
        _complete_otp_delivery(
            phone_number,
            otp_id,
            PhoneOTP.DeliveryStatus.FAILED,
        )
        raise OTPDeliveryUnavailable("OTP delivery is unavailable.") from exc
    finally:
        code = None

    if not _complete_otp_delivery(
        phone_number,
        otp_id,
        PhoneOTP.DeliveryStatus.SENT,
    ):
        raise RegistrationUnavailable("Registration is no longer pending.")

    return settings.OTP_RESEND_COOLDOWN_SECONDS


def issue_registration_otp(phone_number, registration_data):
    return _issue_otp(phone_number, registration_data)


def resend_registration_otp(phone_number):
    return _issue_otp(phone_number)


def _prepare_password_reset_otp(phone_number):
    with transaction.atomic():
        user = (
            User.objects.select_for_update()
            .filter(
                phone_number=phone_number,
                is_active=True,
                is_phone_verified=True,
            )
            .first()
        )
        if user is None:
            return None
        now = timezone.now()
        recent = PhoneOTP.objects.filter(
            phone_number=phone_number,
            purpose=PhoneOTP.Purpose.PASSWORD_RESET,
            created_at__gte=now - timedelta(seconds=settings.OTP_SEND_WINDOW_SECONDS),
        )
        if recent.count() >= settings.OTP_MAX_SENDS_PER_WINDOW:
            oldest = recent.order_by("created_at").first()
            retry_at = oldest.created_at + timedelta(
                seconds=settings.OTP_SEND_WINDOW_SECONDS
            )
            raise OTPRateLimited(_seconds_remaining(retry_at))
        latest = recent.order_by("-created_at", "-pk").first()
        if latest:
            retry_at = latest.created_at + timedelta(
                seconds=settings.OTP_RESEND_COOLDOWN_SECONDS
            )
            if retry_at > now:
                raise OTPRateLimited(_seconds_remaining(retry_at))
        code = generate_otp_code()
        otp = PhoneOTP.objects.create(
            user=user,
            phone_number=phone_number,
            purpose=PhoneOTP.Purpose.PASSWORD_RESET,
            code_hash=make_password(code),
            expires_at=now + timedelta(seconds=settings.OTP_EXPIRY_SECONDS),
        )
        return otp.pk, code


def _complete_password_reset_delivery(phone_number, otp_id, delivery_status):
    with transaction.atomic():
        user = (
            User.objects.select_for_update().filter(phone_number=phone_number).first()
        )
        if user is None or not user.is_active or not user.is_phone_verified:
            return False
        otp = (
            PhoneOTP.objects.select_for_update()
            .filter(
                pk=otp_id,
                user=user,
                phone_number=phone_number,
                purpose=PhoneOTP.Purpose.PASSWORD_RESET,
            )
            .first()
        )
        if otp is None or otp.delivery_status != PhoneOTP.DeliveryStatus.PENDING:
            return False
        now = timezone.now()
        if delivery_status != PhoneOTP.DeliveryStatus.SENT:
            otp.delivery_status = delivery_status
            otp.invalidated_at = now
            otp.save(update_fields=("delivery_status", "invalidated_at"))
            return False
        newer_sent = (
            PhoneOTP.objects.select_for_update()
            .filter(
                user=user,
                phone_number=phone_number,
                purpose=PhoneOTP.Purpose.PASSWORD_RESET,
                delivery_status=PhoneOTP.DeliveryStatus.SENT,
                invalidated_at__isnull=True,
            )
            .filter(
                models.Q(created_at__gt=otp.created_at)
                | models.Q(created_at=otp.created_at, pk__gt=otp.pk)
            )
            .exists()
        )
        if otp.invalidated_at is not None or newer_sent:
            otp.delivery_status = PhoneOTP.DeliveryStatus.FAILED
            otp.invalidated_at = otp.invalidated_at or now
            otp.save(update_fields=("delivery_status", "invalidated_at"))
            return False
        PhoneOTP.objects.select_for_update().filter(
            user=user,
            phone_number=phone_number,
            purpose=PhoneOTP.Purpose.PASSWORD_RESET,
            delivery_status=PhoneOTP.DeliveryStatus.SENT,
            is_used=False,
            invalidated_at__isnull=True,
        ).exclude(pk=otp.pk).update(invalidated_at=now)
        otp.delivery_status = PhoneOTP.DeliveryStatus.SENT
        otp.sent_at = now
        otp.expires_at = now + timedelta(seconds=settings.OTP_EXPIRY_SECONDS)
        otp.save(update_fields=("delivery_status", "sent_at", "expires_at"))
        return True


def issue_password_reset_otp(phone_number):
    prepared = _prepare_password_reset_otp(phone_number)
    if prepared is None:
        return None
    otp_id, code = prepared
    try:
        send_sms_otp(phone_number, code)
    except SMSDeliveryError:
        _complete_password_reset_delivery(
            phone_number, otp_id, PhoneOTP.DeliveryStatus.UNCERTAIN
        )
        raise OTPDeliveryUnavailable("OTP delivery could not be confirmed.")
    except ImproperlyConfigured as exc:
        _complete_password_reset_delivery(
            phone_number, otp_id, PhoneOTP.DeliveryStatus.FAILED
        )
        raise OTPDeliveryUnavailable("OTP delivery is unavailable.") from exc
    finally:
        code = None
    if not _complete_password_reset_delivery(
        phone_number, otp_id, PhoneOTP.DeliveryStatus.SENT
    ):
        raise PasswordResetUnavailable("Password reset is no longer available.")
    return settings.OTP_RESEND_COOLDOWN_SECONDS


def reset_password_with_otp(phone_number, code, new_password):
    with transaction.atomic():
        user = (
            User.objects.select_for_update()
            .filter(phone_number=phone_number, is_active=True, is_phone_verified=True)
            .first()
        )
        if user is None:
            return VerificationResult(VerificationStatus.INVALID)
        otp = (
            PhoneOTP.objects.select_for_update()
            .filter(
                user=user,
                phone_number=phone_number,
                purpose=PhoneOTP.Purpose.PASSWORD_RESET,
                delivery_status=PhoneOTP.DeliveryStatus.SENT,
                is_used=False,
                invalidated_at__isnull=True,
                locked_at__isnull=True,
            )
            .order_by("-sent_at", "-pk")
            .first()
        )
        if otp is None:
            return VerificationResult(VerificationStatus.INVALID)
        now = timezone.now()
        if now >= otp.expires_at:
            otp.invalidated_at = now
            otp.save(update_fields=("invalidated_at",))
            return VerificationResult(VerificationStatus.INVALID)
        if not check_password(code, otp.code_hash):
            otp.failed_attempts = min(
                otp.failed_attempts + 1, settings.OTP_MAX_ATTEMPTS
            )
            fields = ["failed_attempts"]
            if otp.failed_attempts >= settings.OTP_MAX_ATTEMPTS:
                otp.locked_at = now
                otp.invalidated_at = now
                fields.extend(("locked_at", "invalidated_at"))
            otp.save(update_fields=fields)
            return VerificationResult(VerificationStatus.INVALID)
        password_validation.validate_password(new_password, user=user)
        user.set_password(new_password)
        user.save(update_fields=("password",))
        otp.is_used = True
        otp.verified_at = now
        otp.save(update_fields=("is_used", "verified_at"))
        for token in OutstandingToken.objects.filter(user=user).iterator():
            BlacklistedToken.objects.get_or_create(token=token)
        return VerificationResult(VerificationStatus.VERIFIED, user=user)


def verify_registration_otp(phone_number, code):
    with transaction.atomic():
        user = (
            User.objects.select_for_update().filter(phone_number=phone_number).first()
        )
        if user is None or user.is_phone_verified:
            return VerificationResult(VerificationStatus.INVALID)

        otp = (
            PhoneOTP.objects.select_for_update()
            .filter(
                user=user,
                phone_number=phone_number,
                purpose=PhoneOTP.Purpose.REGISTER,
                delivery_status=PhoneOTP.DeliveryStatus.SENT,
                is_used=False,
                invalidated_at__isnull=True,
                locked_at__isnull=True,
            )
            .order_by("-sent_at", "-pk")
            .first()
        )
        if otp is None or not otp.pending_password_hash:
            return VerificationResult(VerificationStatus.INVALID)

        now = timezone.now()
        if now >= otp.expires_at:
            otp.invalidated_at = now
            otp.save(update_fields=("invalidated_at",))
            return VerificationResult(VerificationStatus.INVALID)

        if not check_password(code, otp.code_hash):
            otp.failed_attempts = min(
                otp.failed_attempts + 1,
                settings.OTP_MAX_ATTEMPTS,
            )
            update_fields = ["failed_attempts"]
            if otp.failed_attempts >= settings.OTP_MAX_ATTEMPTS:
                otp.locked_at = now
                otp.invalidated_at = now
                update_fields.extend(("locked_at", "invalidated_at"))
            otp.save(update_fields=update_fields)
            return VerificationResult(VerificationStatus.INVALID)

        otp.is_used = True
        otp.verified_at = now
        otp.save(update_fields=("is_used", "verified_at"))
        user.first_name = otp.pending_first_name
        user.last_name = otp.pending_last_name
        user.email = otp.pending_email
        user.password = otp.pending_password_hash
        user.is_phone_verified = True
        user.is_active = True
        user.save(
            update_fields=(
                "first_name",
                "last_name",
                "email",
                "password",
                "is_phone_verified",
                "is_active",
            )
        )
        return VerificationResult(VerificationStatus.VERIFIED, user=user)


def _login_identifier_hash(phone_number):
    return hmac_new(
        settings.SECRET_KEY.encode(),
        phone_number.encode(),
        sha256,
    ).hexdigest()


def request_client_ip(request):
    # REMOTE_ADDR is the socket peer. X-Forwarded-For is untrusted unless a
    # trusted-proxy policy is explicitly introduced for this deployment.
    return request.META.get("REMOTE_ADDR", "unknown")[:255]


def consume_public_otp_ip_throttle(request):
    identifier_hash = hmac_new(
        settings.SECRET_KEY.encode(),
        f"public-otp-ip:{request_client_ip(request)}".encode(),
        sha256,
    ).hexdigest()
    LoginThrottle.objects.get_or_create(
        identifier_hash=identifier_hash,
        defaults={"window_started_at": timezone.now()},
    )
    with transaction.atomic():
        throttle = LoginThrottle.objects.select_for_update().get(
            identifier_hash=identifier_hash
        )
        now = timezone.now()
        window = timedelta(seconds=settings.OTP_IP_WINDOW_SECONDS)
        if throttle.blocked_until and throttle.blocked_until > now:
            return _seconds_remaining(throttle.blocked_until)
        if now >= throttle.window_started_at + window:
            throttle.failed_attempts = 0
            throttle.window_started_at = now
            throttle.blocked_until = None
        throttle.failed_attempts += 1
        if throttle.failed_attempts >= settings.OTP_IP_MAX_ATTEMPTS:
            throttle.blocked_until = throttle.window_started_at + window
        throttle.save(
            update_fields=(
                "failed_attempts",
                "window_started_at",
                "blocked_until",
                "updated_at",
            )
        )
    return None


@dataclass(frozen=True)
class LoginResult:
    user: User | None
    retry_after: int | None = None


def authenticate_with_throttle(request, phone_number, password):
    identifier_hash = _login_identifier_hash(phone_number)
    LoginThrottle.objects.get_or_create(
        identifier_hash=identifier_hash,
        defaults={"window_started_at": timezone.now()},
    )

    with transaction.atomic():
        throttle = LoginThrottle.objects.select_for_update().get(
            identifier_hash=identifier_hash
        )
        now = timezone.now()
        if throttle.blocked_until and throttle.blocked_until > now:
            return LoginResult(None, _seconds_remaining(throttle.blocked_until))

        window_delta = timedelta(seconds=settings.LOGIN_FAILURE_WINDOW_SECONDS)
        if now >= throttle.window_started_at + window_delta:
            throttle.failed_attempts = 0
            throttle.window_started_at = now
            throttle.blocked_until = None

        user = authenticate(
            request=request,
            phone_number=phone_number,
            password=password,
        )
        if user is not None and user.is_active and user.is_phone_verified:
            throttle.delete()
            return LoginResult(user)

        throttle.failed_attempts += 1
        if throttle.failed_attempts >= settings.LOGIN_MAX_ATTEMPTS:
            throttle.blocked_until = now + timedelta(
                seconds=settings.LOGIN_BLOCK_SECONDS
            )
        throttle.save(
            update_fields=(
                "failed_attempts",
                "window_started_at",
                "blocked_until",
                "updated_at",
            )
        )
        retry_after = (
            _seconds_remaining(throttle.blocked_until)
            if throttle.blocked_until
            else None
        )
        return LoginResult(None, retry_after)
