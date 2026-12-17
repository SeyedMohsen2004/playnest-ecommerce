from __future__ import annotations

import base64
import hashlib
import logging
from dataclasses import dataclass
from threading import Lock
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)


class TorobPayError(Exception):
    """Safe provider failure; never includes request credentials or tokens."""


class TorobPayTransportError(TorobPayError):
    pass


@dataclass(frozen=True)
class TorobPayTokenResult:
    payment_token: str
    payment_page_url: str


@dataclass(frozen=True)
class TorobPayOperationResult:
    transaction_id: str
    status: str = ""
    amount: int | None = None


class TorobPayService:
    TIMEOUT = (5, 15)
    TOKEN_CACHE_KEY = "payments.torobpay.oauth.v1"
    _token_lock = Lock()

    def __init__(self):
        self.base_url = settings.TOROBPAY_BASE_URL.rstrip("/")
        parsed = urlsplit(self.base_url)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or not host
            or not (host == "torobpay.com" or host.endswith(".torobpay.com"))
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise TorobPayError("TorobPay must be configured with an HTTPS base URL.")
        self.base_url = self.base_url

    def _credentials_configured(self):
        return all(
            (
                settings.TOROBPAY_CLIENT_ID,
                settings.TOROBPAY_CLIENT_SECRET,
                settings.TOROBPAY_USERNAME,
                settings.TOROBPAY_PASSWORD,
            )
        )

    def access_token(self):
        token = cache.get(self._token_cache_key())
        if token:
            return token
        with self._token_lock:
            cache_key = self._token_cache_key()
            token = cache.get(cache_key)
            if token:
                return token
            if not self._credentials_configured():
                raise TorobPayError("TorobPay is not configured.")
            raw = f"{settings.TOROBPAY_CLIENT_ID}:{settings.TOROBPAY_CLIENT_SECRET}"
            basic = base64.b64encode(raw.encode("utf-8")).decode("ascii")
            data = self._request(
                "POST",
                "/api/online/v1/oauth/token",
                headers={"Authorization": f"Basic {basic}"},
                json={
                    "username": settings.TOROBPAY_USERNAME,
                    "password": settings.TOROBPAY_PASSWORD,
                },
                envelope=False,
            )
            token = data.get("access_token")
            if not isinstance(token, str) or not token:
                raise TorobPayTransportError(
                    "TorobPay returned an invalid token response."
                )
            # Provider documents a one-hour JWT; leave a ten-minute safety margin.
            cache.set(cache_key, token, timeout=50 * 60)
            return token

    @staticmethod
    def _token_cache_key():
        credential_material = "\0".join(
            (
                settings.TOROBPAY_CLIENT_ID,
                settings.TOROBPAY_CLIENT_SECRET,
                settings.TOROBPAY_USERNAME,
                settings.TOROBPAY_PASSWORD,
            )
        )
        fingerprint = hashlib.sha256(credential_material.encode("utf-8")).hexdigest()
        return f"{TorobPayService.TOKEN_CACHE_KEY}.{fingerprint}"

    def eligible(self, amount_rial, *, cache_ttl=0):
        if not 200_000 <= amount_rial <= 1_000_000_000:
            return {"eligible": False, "title_message": "", "description": ""}
        cache_key = (
            f"payments.torobpay.eligibility.v1.{self._token_cache_key()}.{amount_rial}"
        )
        if cache_ttl:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached
        response = self._request(
            "GET",
            "/api/online/offer/v1/eligible",
            headers={"Authorization": f"Bearer {self.access_token()}"},
            params={"amount": amount_rial},
        )
        if not isinstance(response.get("eligible"), bool):
            raise TorobPayTransportError("TorobPay eligibility response is malformed.")
        result = {
            "eligible": response["eligible"],
            "title_message": str(response.get("title_message") or ""),
            "description": str(response.get("description") or ""),
        }
        if cache_ttl:
            cache.set(cache_key, result, timeout=min(max(int(cache_ttl), 1), 60))
        return result

    def create_payment(self, payload):
        response = self._request(
            "POST",
            "/api/online/payment/v1/token",
            headers={"Authorization": f"Bearer {self.access_token()}"},
            json=payload,
        )
        token = response.get("paymentToken")
        url = response.get("paymentPageUrl")
        if not isinstance(token, str) or not token or not isinstance(url, str):
            raise TorobPayTransportError(
                "TorobPay returned an invalid payment response."
            )
        self.validate_payment_url(url)
        return TorobPayTokenResult(token, url)

    def verify(self, payment_token):
        return self._operation("POST", "/api/online/payment/v1/verify", payment_token)

    def settle(self, payment_token):
        return self._operation("POST", "/api/online/payment/v1/settle", payment_token)

    def revert(self, payment_token):
        return self._operation("POST", "/api/online/payment/v1/revert", payment_token)

    def cancel(self, payment_token):
        return self._operation("POST", "/api/online/payment/v1/cancel", payment_token)

    def status(self, payment_token):
        response = self._request(
            "GET",
            "/api/online/payment/v1/status",
            headers={"Authorization": f"Bearer {self.access_token()}"},
            params={"paymentToken": payment_token},
        )
        status_value = response.get("status")
        amount = response.get("amount")
        raw_transaction_id = response.get("transactionId")
        transaction_id = (
            str(raw_transaction_id).strip()
            if isinstance(raw_transaction_id, (str, int))
            and not isinstance(raw_transaction_id, bool)
            else ""
        )
        if status_value not in {"PENDING", "VERIFY", "SETTLE", "REVERT"}:
            raise TorobPayTransportError("TorobPay returned an unknown payment status.")
        if (
            not isinstance(amount, int)
            or isinstance(amount, bool)
            or amount < 0
            or not transaction_id
        ):
            raise TorobPayTransportError("TorobPay status response is malformed.")
        return TorobPayOperationResult(transaction_id, status_value, amount)

    def _operation(self, method, path, payment_token):
        response = self._request(
            method,
            path,
            headers={"Authorization": f"Bearer {self.access_token()}"},
            json={"paymentToken": payment_token},
        )
        raw_transaction_id = response.get("transactionId")
        if not isinstance(raw_transaction_id, (str, int)) or isinstance(
            raw_transaction_id, bool
        ):
            raise TorobPayTransportError("TorobPay operation response is malformed.")
        transaction_id = str(raw_transaction_id).strip()
        if not transaction_id:
            raise TorobPayTransportError("TorobPay operation response is malformed.")
        return TorobPayOperationResult(transaction_id)

    def _request(
        self, method, path, *, headers=None, json=None, params=None, envelope=True
    ):
        url = f"{self.base_url}{path}"
        request_headers = {"Accept": "application/json", **(headers or {})}
        if json is not None:
            request_headers["Content-Type"] = "application/json"
        try:
            response = requests.request(
                method,
                url,
                headers=request_headers,
                json=json,
                params=params,
                timeout=self.TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            logger.warning("TorobPay network request failed for %s.", path)
            raise TorobPayTransportError(
                "TorobPay is temporarily unavailable."
            ) from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise TorobPayTransportError(
                "TorobPay returned an invalid response."
            ) from exc
        if not isinstance(body, dict) or not 200 <= response.status_code < 300:
            code = (
                (body.get("error") or {}).get("code")
                if isinstance(body, dict)
                else None
            )
            logger.warning(
                "TorobPay request rejected for %s (HTTP %s, provider code %s).",
                path,
                response.status_code,
                code,
            )
            raise TorobPayError("TorobPay could not process the request.")
        if not envelope:
            return body
        data = body.get("response")
        if body.get("successful") is not True or not isinstance(data, dict):
            raise TorobPayError("TorobPay could not process the request.")
        return data

    @staticmethod
    def validate_payment_url(url):
        if not isinstance(url, str) or not url or len(url) > 1000:
            raise TorobPayTransportError("TorobPay returned an unsafe payment URL.")
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or not host
            or not (host == "torobpay.com" or host.endswith(".torobpay.com"))
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or parsed.fragment
        ):
            raise TorobPayTransportError("TorobPay returned an unsafe payment URL.")
        return url
