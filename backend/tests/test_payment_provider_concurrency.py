from concurrent.futures import ThreadPoolExecutor
from threading import Event
from urllib.parse import urlencode
from unittest.mock import patch

import pytest
from django.db import close_old_connections
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from orders.models import Order
from payments.models import Payment
from payments.services import (
    _claim_provider_operation,
    _record_reconciliation_observation,
    _set_provider_operation_stage,
    reconcile_torobpay_payment,
    record_verification_uncertainty,
    revert_torobpay_payment,
)
from payments.services.torobpay import TorobPayOperationResult, TorobPayService

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def provider_settings(settings):
    settings.TOROBPAY_CLIENT_ID = "test-client"
    settings.TOROBPAY_CLIENT_SECRET = "test-secret"
    settings.TOROBPAY_USERNAME = "test-user"
    settings.TOROBPAY_PASSWORD = "test-password"
    settings.TOROBPAY_BASE_URL = "https://cpg.torobpay.com"
    settings.TOROBPAY_RETURN_URL = (
        "https://api.example.test/payments/torobpay/callback/"
    )


@pytest.fixture
def torob_payment():
    user = User.objects.create_user(
        phone_number="09120000321", password="StrongPass!42", is_active=True
    )
    order = Order.objects.create(
        user=user,
        subtotal_amount=200_000,
        total_amount=245_000,
        shipping_cost=45_000,
        shipping_address="Test address",
        postal_code="1234567890",
        recipient_name="Test buyer",
        recipient_phone=user.phone_number,
        shipping_city="Tabriz",
        shipping_province="East Azerbaijan",
    )
    return Payment.objects.create(
        user=user,
        order=order,
        gateway=Payment.Gateway.TOROBPAY,
        amount=245_000,
        subtotal_amount=200_000,
        shipping_amount=45_000,
        transaction_id="tx-concurrency-001",
        gateway_token="private-test-token",
    )


def _call_in_worker(callable_):
    close_old_connections()
    try:
        return callable_()
    finally:
        close_old_connections()


def _status(transaction_id, status):
    return TorobPayOperationResult(transaction_id, status, 2_450_000)


def _callback(payment, state="OK"):
    client = APIClient()
    body = urlencode(
        {
            "transactionId": payment.transaction_id,
            "state": state,
            "amount": "2450000",
        }
    )
    return client.generic(
        "POST",
        reverse("payments:torobpay-callback"),
        body,
        content_type="application/x-www-form-urlencoded",
    )


def test_two_simultaneous_callbacks_issue_one_provider_operation_sequence(
    torob_payment,
):
    entered_status = Event()
    release_status = Event()
    status_results = iter(
        (
            _status("provider-001", "PENDING"),
            _status("provider-001", "SETTLE"),
        )
    )

    def status(_token):
        entered_status.set()
        assert release_status.wait(10)
        return next(status_results)

    with (
        patch.object(TorobPayService, "status", side_effect=status) as status_call,
        patch.object(
            TorobPayService,
            "verify",
            return_value=TorobPayOperationResult("provider-001"),
        ) as verify,
        patch.object(
            TorobPayService,
            "settle",
            return_value=TorobPayOperationResult("provider-001"),
        ) as settle,
    ):
        with ThreadPoolExecutor(max_workers=1) as pool:
            callback_future = pool.submit(
                _call_in_worker, lambda: _callback(torob_payment)
            )
            assert entered_status.wait(10)
            concurrent_response = _callback(torob_payment)
            release_status.set()
            callback_response = callback_future.result(timeout=15)

    torob_payment.refresh_from_db()
    torob_payment.order.refresh_from_db()
    assert concurrent_response.status_code == callback_response.status_code == 302
    assert torob_payment.status == Payment.Status.PAID
    assert torob_payment.order.status == Order.Status.PAID
    assert torob_payment.provider_transaction_id == "provider-001"
    assert (
        status_call.call_count == 2
    )  # initial status and post-settlement confirmation
    verify.assert_called_once_with("private-test-token")
    settle.assert_called_once_with("private-test-token")


def test_callback_racing_reconciliation_does_not_duplicate_provider_calls(
    torob_payment,
):
    entered_status = Event()
    release_status = Event()

    def status(_token):
        entered_status.set()
        assert release_status.wait(10)
        return _status("provider-001", "PENDING")

    with (
        patch.object(TorobPayService, "status", side_effect=status) as status_call,
        patch.object(TorobPayService, "verify") as verify,
        patch.object(TorobPayService, "settle") as settle,
    ):
        with ThreadPoolExecutor(max_workers=1) as pool:
            reconciliation = pool.submit(
                _call_in_worker,
                lambda: reconcile_torobpay_payment(torob_payment.pk),
            )
            assert entered_status.wait(10)
            callback_response = _callback(torob_payment)
            release_status.set()
            assert reconciliation.result(timeout=15) is None

    torob_payment.refresh_from_db()
    assert callback_response.status_code == 302
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.status_from_gateway == "PENDING"
    status_call.assert_called_once_with("private-test-token")
    verify.assert_not_called()
    settle.assert_not_called()


def test_two_reconciliation_workers_cannot_both_claim_provider_operations(
    torob_payment,
):
    entered_status = Event()
    release_status = Event()

    def status(_token):
        entered_status.set()
        assert release_status.wait(10)
        return _status("provider-001", "PENDING")

    with patch.object(TorobPayService, "status", side_effect=status) as status_call:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(
                _call_in_worker,
                lambda: reconcile_torobpay_payment(torob_payment.pk),
            )
            assert entered_status.wait(10)
            second = reconcile_torobpay_payment(torob_payment.pk)
            release_status.set()
            assert first.result(timeout=15) is None
    assert second is None
    status_call.assert_called_once_with("private-test-token")


def test_settlement_and_revert_cannot_be_claimed_concurrently(torob_payment):
    entered_status = Event()
    release_status = Event()
    status_results = iter(
        (
            _status("provider-001", "VERIFY"),
            _status("provider-001", "SETTLE"),
        )
    )

    def sequential_status(_token):
        result = next(status_results)
        if result.status == "VERIFY":
            entered_status.set()
            assert release_status.wait(10)
        return result

    with (
        patch.object(TorobPayService, "status", side_effect=sequential_status),
        patch.object(
            TorobPayService,
            "settle",
            return_value=TorobPayOperationResult("provider-001"),
        ) as settle,
        patch.object(TorobPayService, "revert") as revert,
    ):
        with ThreadPoolExecutor(max_workers=1) as pool:
            reconciliation = pool.submit(
                _call_in_worker,
                lambda: reconcile_torobpay_payment(torob_payment.pk),
            )
            assert entered_status.wait(10)
            assert revert_torobpay_payment(torob_payment.pk) == ("UNRESOLVED", None)
            release_status.set()
            result = reconciliation.result(timeout=15)

    torob_payment.refresh_from_db()
    assert result is not None and result.order_paid is True
    assert torob_payment.status == Payment.Status.PAID
    settle.assert_called_once_with("private-test-token")
    revert.assert_not_called()


def test_expired_claim_is_fenced_from_stale_observation_and_stage_write(torob_payment):
    from datetime import timedelta

    from django.utils import timezone

    stale_owner = _claim_provider_operation(torob_payment.pk)
    assert stale_owner is not None
    Payment.objects.filter(pk=torob_payment.pk).update(
        provider_operation_lease_until=timezone.now() - timedelta(seconds=1)
    )
    new_owner = _claim_provider_operation(torob_payment.pk)
    assert new_owner is not None and new_owner != stale_owner

    assert (
        _record_reconciliation_observation(
            torob_payment.pk, "STALE_STATUS", stale_owner
        )
        is None
    )
    assert (
        _set_provider_operation_stage(torob_payment.pk, stale_owner, "settlement_sent")
        is False
    )
    assert (
        _set_provider_operation_stage(torob_payment.pk, new_owner, "verify_sent")
        is True
    )
    torob_payment.refresh_from_db()
    assert torob_payment.last_reconciliation_outcome == ""
    assert torob_payment.provider_operation_stage == "verify_sent"


def test_stale_worker_cannot_write_uncertainty_after_claim_changes(torob_payment):
    from datetime import timedelta

    from django.utils import timezone

    stale_owner = _claim_provider_operation(torob_payment.pk)
    Payment.objects.filter(pk=torob_payment.pk).update(
        provider_operation_lease_until=timezone.now() - timedelta(seconds=1)
    )
    new_owner = _claim_provider_operation(torob_payment.pk)
    before = Payment.objects.get(pk=torob_payment.pk)

    record_verification_uncertainty(
        torob_payment.pk,
        callback_status="STALE",
        gateway_message="stale worker result",
        ownership_token=stale_owner,
    )

    after = Payment.objects.get(pk=torob_payment.pk)
    assert new_owner != stale_owner
    assert after.provider_operation_token == new_owner
    assert after.status_from_gateway == before.status_from_gateway
    assert after.gateway_message == before.gateway_message


def test_ambiguous_provider_operation_is_not_replayed(torob_payment):
    from payments.services.torobpay import TorobPayTransportError

    torob_payment.status_from_gateway = "OK"
    torob_payment.provider_operation_stage = "settlement_sent"
    torob_payment.save(
        update_fields=("status_from_gateway", "provider_operation_stage")
    )
    with (
        patch.object(
            TorobPayService,
            "status",
            return_value=_status("provider-001", "VERIFY"),
        ),
        patch.object(
            TorobPayService,
            "settle",
            side_effect=TorobPayTransportError("ambiguous timeout"),
        ) as settle,
    ):
        assert reconcile_torobpay_payment(torob_payment.pk) is None
    settle.assert_not_called()
    torob_payment.refresh_from_db()
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.provider_operation_stage == "settlement_sent"


def test_active_provider_lease_blocks_manual_resolution(client, torob_payment):
    staff = User.objects.create_superuser(
        phone_number="09120000322", password="StrongPass!42"
    )
    torob_payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
    torob_payment.manual_review_required = True
    torob_payment.save(update_fields=("attempt_lifecycle", "manual_review_required"))
    owner = _claim_provider_operation(torob_payment.pk)
    assert owner is not None

    client.force_login(staff)
    response = client.post(
        reverse("admin:payments_payment_resolve_uncertain", args=(torob_payment.pk,)),
        {"reason": "Provider state checked", "evidence": "provider-case-123"},
    )

    torob_payment.refresh_from_db()
    assert response.status_code == 200
    assert torob_payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.provider_operation_token == owner


def test_admin_cannot_close_attempt_with_confirmed_verify_evidence(
    client, torob_payment
):
    staff = User.objects.create_superuser(
        phone_number="09120000323", password="StrongPass!42"
    )
    torob_payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
    torob_payment.verified_at = timezone.now()
    torob_payment.save(update_fields=("attempt_lifecycle", "verified_at"))

    client.force_login(staff)
    response = client.post(
        reverse("admin:payments_payment_resolve_uncertain", args=(torob_payment.pk,)),
        {"reason": "Provider evidence reviewed", "evidence": "case-verified"},
    )

    torob_payment.refresh_from_db()
    assert response.status_code == 200
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN
    assert torob_payment.verified_at is not None


def test_admin_cannot_close_attempt_after_ambiguous_provider_mutation(
    client, torob_payment
):
    staff = User.objects.create_superuser(
        phone_number="09120000324", password="StrongPass!42"
    )
    torob_payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
    torob_payment.provider_operation_stage = "settlement_sent"
    torob_payment.save(update_fields=("attempt_lifecycle", "provider_operation_stage"))

    client.force_login(staff)
    response = client.post(
        reverse("admin:payments_payment_resolve_uncertain", args=(torob_payment.pk,)),
        {"reason": "Provider evidence reviewed", "evidence": "case-123"},
    )

    torob_payment.refresh_from_db()
    assert response.status_code == 200
    assert torob_payment.status == Payment.Status.PENDING
    assert torob_payment.attempt_lifecycle == Payment.AttemptLifecycle.UNCERTAIN
    assert torob_payment.provider_operation_stage == "settlement_sent"


def test_failed_uncertain_attempt_can_recover_from_authoritative_settlement(
    torob_payment,
):
    torob_payment.status = Payment.Status.FAILED
    torob_payment.attempt_lifecycle = Payment.AttemptLifecycle.UNCERTAIN
    torob_payment.save(update_fields=("status", "attempt_lifecycle"))
    with patch.object(
        TorobPayService,
        "status",
        return_value=_status("provider-001", "SETTLE"),
    ):
        result = reconcile_torobpay_payment(torob_payment.pk)

    torob_payment.refresh_from_db()
    assert result is not None and result.order_paid is True
    assert torob_payment.status == Payment.Status.PAID
