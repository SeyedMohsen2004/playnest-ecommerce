from django.db import migrations, models
from django.db.models import Count, Q


def definitively_failed_zarinpal_q():
    return (
        Q(gateway="zarinpal")
        & Q(status="failed")
        & Q(status_from_gateway="NOK")
        & (Q(ref_id__isnull=True) | Q(ref_id=""))
        & Q(verified_at__isnull=True)
        & Q(paid_at__isnull=True)
    )


def preflight_unresolved_duplicates(apps, schema_editor):
    Payment = apps.get_model("payments", "Payment")
    db = schema_editor.connection.alias
    # Predict the conservative backfill against old columns before adding any
    # schema. This lets operators reconcile conflicts without a half migration.
    duplicates = list(
        Payment.objects.using(db)
        .exclude(status="paid")
        .exclude(definitively_failed_zarinpal_q())
        .values("order_id")
        .annotate(attempt_count=Count("pk"))
        .filter(attempt_count__gt=1)
        .order_by("order_id")
        .values_list("order_id", flat=True)[:20]
    )
    if duplicates:
        raise RuntimeError(
            "Cannot add unique_unresolved_payment_attempt_per_order safely. "
            "Orders with multiple non-paid legacy payment attempts: "
            f"{duplicates[:20]}. Reconcile each provider attempt and mark only "
            "documented terminal outcomes before retrying this migration."
        )


def backfill_attempt_lifecycle(apps, schema_editor):
    Payment = apps.get_model("payments", "Payment")
    db = schema_editor.connection.alias
    for payment in Payment.objects.using(db).all().iterator():
        has_handle = bool(payment.authority or payment.gateway_token)
        if payment.status == "paid":
            lifecycle = "terminal"
            stage = "authority_or_token_received" if has_handle else "not_started"
        elif (
            payment.gateway == "zarinpal"
            and payment.status == "failed"
            and payment.status_from_gateway == "NOK"
            and not payment.ref_id
            and payment.verified_at is None
            and payment.paid_at is None
        ):
            lifecycle = "terminal"
            stage = "authority_or_token_received" if has_handle else "create_request_sent"
        elif has_handle:
            lifecycle = "uncertain" if payment.status != "pending" else "open"
            stage = "authority_or_token_received"
        else:
            # Old code discarded request-in-progress markers after exceptions;
            # absence of a local authority does not prove no authority exists.
            lifecycle = "uncertain"
            stage = "create_request_sent"
        Payment.objects.using(db).filter(pk=payment.pk).update(
            attempt_lifecycle=lifecycle,
            request_stage=stage,
        )
    duplicate_orders = list(
        Payment.objects.using(db)
        .filter(attempt_lifecycle__in=("open", "uncertain"))
        .values("order_id")
        .annotate(attempt_count=Count("pk"))
        .filter(attempt_count__gt=1)
        .values_list("order_id", flat=True)[:20]
    )
    if duplicate_orders:
        raise RuntimeError(
            "Cannot add unique_unresolved_payment_attempt_per_order safely. "
            "Orders with multiple unresolved legacy payment attempts: "
            f"{duplicate_orders}. Reconcile each provider attempt and mark only "
            "documented terminal outcomes before retrying this migration."
        )


class Migration(migrations.Migration):
    dependencies = [("payments", "0003_torobpay_and_payment_settings")]

    operations = [
        migrations.RunPython(preflight_unresolved_duplicates, migrations.RunPython.noop),
        migrations.AddField(
            model_name="payment",
            name="attempt_lifecycle",
            field=models.CharField(
                choices=[("open", "Open"), ("uncertain", "Uncertain"), ("terminal", "Terminal")],
                default="open",
                max_length=12,
            ),
        ),
        migrations.AddField(
            model_name="payment",
            name="request_stage",
            field=models.CharField(
                choices=[
                    ("not_started", "Not started"),
                    ("eligibility_check", "Eligibility check"),
                    ("create_request_sent", "Create request sent"),
                    ("authority_or_token_received", "Gateway handle received"),
                ],
                default="not_started",
                max_length=32,
            ),
        ),
        migrations.RunPython(backfill_attempt_lifecycle, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="payment",
            constraint=models.CheckConstraint(
                condition=Q(attempt_lifecycle__in=("open", "uncertain", "terminal")),
                name="payment_attempt_lifecycle_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="payment",
            constraint=models.CheckConstraint(
                condition=Q(
                    request_stage__in=(
                        "not_started",
                        "eligibility_check",
                        "create_request_sent",
                        "authority_or_token_received",
                    )
                ),
                name="payment_request_stage_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="payment",
            constraint=models.UniqueConstraint(
                fields=("order",),
                condition=Q(attempt_lifecycle__in=("open", "uncertain")),
                name="unique_unresolved_payment_attempt_per_order",
            ),
        ),
    ]
