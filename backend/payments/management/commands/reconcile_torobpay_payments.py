import logging

from django.core.management.base import BaseCommand

from payments.models import Payment
from payments.services import reconcile_torobpay_payment
from payments.services.torobpay import TorobPayError

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Reconcile unresolved TorobPay attempts using the provider status endpoint."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=100)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        processed = 0
        resolved = 0
        unresolved = 0
        failed = 0
        batch_size = options["batch_size"]
        if not 1 <= batch_size <= 1000:
            self.stderr.write("--batch-size must be between 1 and 1000")
            return
        payments = (
            Payment.objects.filter(
                gateway=Payment.Gateway.TOROBPAY,
                attempt_lifecycle__in=(
                    Payment.AttemptLifecycle.OPEN,
                    Payment.AttemptLifecycle.UNCERTAIN,
                ),
            )
            .exclude(gateway_token="")
            .order_by("created_at")
            .values_list("pk", flat=True)[:batch_size]
        )
        if options["dry_run"]:
            count = len(list(payments))
            self.stdout.write(f"Would inspect {count} TorobPay attempt(s).")
            return
        for payment_id in payments:
            processed += 1
            try:
                result = reconcile_torobpay_payment(payment_id)
            except TorobPayError:
                unresolved += 1
                failed += 1
                logger.warning(
                    "TorobPay payment reconciliation remains unresolved.",
                    extra={"payment_id": payment_id},
                )
                continue
            except Exception:
                unresolved += 1
                failed += 1
                logger.error(
                    "TorobPay payment reconciliation failed unexpectedly "
                    "(error type %s).",
                    "unexpected_error",
                    extra={"payment_id": payment_id},
                )
                continue
            if result is None:
                unresolved += 1
            else:
                resolved += 1
        self.stdout.write(
            self.style.SUCCESS(
                f"Processed {processed}; resolved {resolved}; unresolved "
                f"{unresolved}; failed {failed}."
            )
        )
