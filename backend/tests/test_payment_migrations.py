from datetime import datetime, timezone

import pytest
from django.db import connections
from django.db.migrations.executor import MigrationExecutor


pytestmark = pytest.mark.django_db(transaction=True)

BEFORE_LIFECYCLE = [("payments", "0003_torobpay_and_payment_settings")]
LATEST = [
    ("payments", "0007_provider_operation_stage"),
    ("orders", "0015_order_shipping_city_province"),
]


def historical_records(executor):
    apps = executor.loader.project_state(BEFORE_LIFECYCLE).apps
    User = apps.get_model("accounts", "User")
    Order = apps.get_model("orders", "Order")
    Payment = apps.get_model("payments", "Payment")
    user = User.objects.create(
        phone_number="09129990001",
        first_name="Synthetic",
        last_name="User",
    )

    def make_order():
        return Order.objects.create(
            user_id=user.pk,
            status="pending",
            total_amount=2500,
            shipping_address="Synthetic address",
            postal_code="1234567890",
            recipient_name="Synthetic recipient",
            recipient_phone=user.phone_number,
        )

    def make_payment(order, **values):
        fields = {
            "user_id": user.pk,
            "order_id": order.pk,
            "gateway": "zarinpal",
            "amount": 2500,
            "status": "pending",
            "status_from_gateway": "",
            "authority": None,
            "ref_id": None,
            "paid_at": None,
            "verified_at": None,
            "subtotal_amount": 2500,
            "coupon_discount_amount": 0,
            "online_discount_percentage": 0,
            "online_discount_amount": 0,
            "shipping_amount": 0,
        }
        fields.update(values)
        return Payment.objects.create(**fields)

    return make_order, make_payment


def test_lifecycle_backfill_classifies_legacy_attempts_conservatively():
    connection = connections["default"]
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE_LIFECYCLE)
    try:
        make_order, make_payment = historical_records(executor)
        duplicate_order = make_order()
        failed_one = make_payment(
            duplicate_order,
            status="failed",
            status_from_gateway="NOK",
            authority="AUTH-FAIL-1",
        )
        failed_two = make_payment(
            duplicate_order,
            status="failed",
            status_from_gateway="NOK",
            authority="AUTH-FAIL-2",
        )

        no_nok = make_payment(
            make_order(), status="failed", authority="AUTH-NO-NOK"
        )
        pending = make_payment(make_order(), authority="AUTH-PENDING")
        successful_evidence = make_payment(
            make_order(),
            status="failed",
            status_from_gateway="NOK",
            authority="AUTH-REF-EVIDENCE",
            ref_id="REF-SYNTHETIC",
            amount=2500,
            subtotal_amount=2500,
        )
        verified_evidence = make_payment(
            make_order(),
            status="failed",
            status_from_gateway="NOK",
            authority="AUTH-VERIFY-EVIDENCE",
            verified_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        paid_evidence = make_payment(
            make_order(),
            status="failed",
            status_from_gateway="NOK",
            authority="AUTH-PAID-AT-EVIDENCE",
            paid_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        no_handle = make_payment(make_order())
        paid = make_payment(make_order(), status="paid", authority="AUTH-PAID")

        executor = MigrationExecutor(connection)
        executor.migrate(LATEST)
        Payment = executor.loader.project_state(LATEST).apps.get_model(
            "payments", "Payment"
        )
        lifecycle_by_id = dict(
            Payment.objects.values_list("pk", "attempt_lifecycle")
        )

        assert lifecycle_by_id[failed_one.pk] == "terminal"
        assert lifecycle_by_id[failed_two.pk] == "terminal"
        assert lifecycle_by_id[no_nok.pk] == "uncertain"
        assert lifecycle_by_id[pending.pk] == "open"
        assert lifecycle_by_id[successful_evidence.pk] == "uncertain"
        assert lifecycle_by_id[verified_evidence.pk] == "uncertain"
        assert lifecycle_by_id[paid_evidence.pk] == "uncertain"
        assert lifecycle_by_id[no_handle.pk] == "uncertain"
        assert lifecycle_by_id[paid.pk] == "terminal"

        preserved = Payment.objects.get(pk=successful_evidence.pk)
        assert preserved.amount == 2500
        assert preserved.subtotal_amount == 2500
        assert preserved.ref_id == "REF-SYNTHETIC"
        assert preserved.verified_at is None
        assert preserved.paid_at is None
    finally:
        MigrationExecutor(connection).migrate(LATEST)


def test_preflight_rejects_multiple_unresolved_attempts_without_partial_state():
    connection = connections["default"]
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE_LIFECYCLE)
    user_id = None
    try:
        make_order, make_payment = historical_records(executor)
        apps = executor.loader.project_state(BEFORE_LIFECYCLE).apps
        User = apps.get_model("accounts", "User")
        Order = apps.get_model("orders", "Order")
        Payment = apps.get_model("payments", "Payment")
        user_id = User.objects.get(phone_number="09129990001").pk
        order = make_order()
        make_payment(order, status="failed", authority="AUTH-UNCERTAIN-1")
        make_payment(order, status="failed", authority="AUTH-UNCERTAIN-2")

        with pytest.raises(RuntimeError, match=rf"\[{order.pk}\]"):
            MigrationExecutor(connection).migrate(LATEST)

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT name FROM django_migrations "
                "WHERE app = 'payments' AND name = '0004_payment_attempt_lifecycle'"
            )
            assert cursor.fetchone() is None
        with connection.cursor() as cursor:
            columns = {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, "payments_payment"
                )
            }
        assert "attempt_lifecycle" not in columns
        assert "request_stage" not in columns
    finally:
        if user_id is not None:
            Payment.objects.filter(user_id=user_id).delete()
            Order.objects.filter(user_id=user_id).delete()
            User.objects.filter(pk=user_id).delete()
        MigrationExecutor(connection).migrate(LATEST)
