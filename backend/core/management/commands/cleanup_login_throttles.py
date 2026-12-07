from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from accounts.models import LoginThrottle


class Command(BaseCommand):
    help = "Delete a bounded batch of expired login and public OTP throttle rows."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=500)

    def handle(self, *args, **options):
        batch_size = options["batch_size"]
        if not 1 <= batch_size <= 5000:
            raise CommandError("--batch-size must be between 1 and 5000.")

        now = timezone.now()
        retention_seconds = max(
            settings.LOGIN_FAILURE_WINDOW_SECONDS,
            settings.OTP_IP_WINDOW_SECONDS,
        )
        expired_before = now - timedelta(seconds=retention_seconds)
        stale = (
            LoginThrottle.objects.filter(window_started_at__lte=expired_before)
            .filter(Q(blocked_until__isnull=True) | Q(blocked_until__lte=now))
            .order_by("pk")
        )
        stale_ids = list(stale.values_list("pk", flat=True)[:batch_size])
        # Recheck expiry at deletion time so a throttle refreshed after ID
        # selection is not removed by this cleanup pass.
        deleted, _ = (
            LoginThrottle.objects.filter(
                pk__in=stale_ids,
                window_started_at__lte=expired_before,
            )
            .filter(Q(blocked_until__isnull=True) | Q(blocked_until__lte=now))
            .delete()
        )
        self.stdout.write(f"Deleted {deleted} expired throttle records.")
