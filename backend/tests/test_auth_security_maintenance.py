from datetime import timedelta
from io import StringIO

import pytest
from django.db.models.query import QuerySet
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.models import LoginThrottle, User
from core.management.commands.cleanup_login_throttles import Command

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("phone", ["09۱۲۳۴۵۶۷۸۹", "09١٢٣٤٥٦٧٨٩"])
def test_model_phone_validator_rejects_non_ascii_digits(phone):
    user = User(
        phone_number=phone,
        first_name="Test",
        last_name="User",
        email="",
    )

    with pytest.raises(ValidationError):
        user.full_clean()


def test_cleanup_command_deletes_only_expired_throttles_and_is_bounded(settings):
    now = timezone.now()
    expired = LoginThrottle.objects.create(
        identifier_hash="a" * 64,
        window_started_at=now
        - timedelta(
            seconds=max(
                settings.LOGIN_FAILURE_WINDOW_SECONDS, settings.OTP_IP_WINDOW_SECONDS
            )
            + 1
        ),
    )
    active_window = LoginThrottle.objects.create(
        identifier_hash="b" * 64,
        window_started_at=now,
    )
    active_block = LoginThrottle.objects.create(
        identifier_hash="c" * 64,
        window_started_at=now - timedelta(days=2),
        blocked_until=now + timedelta(minutes=5),
    )

    output = StringIO()
    call_command("cleanup_login_throttles", batch_size=1, stdout=output)

    assert not LoginThrottle.objects.filter(pk=expired.pk).exists()
    assert LoginThrottle.objects.filter(pk=active_window.pk).exists()
    assert LoginThrottle.objects.filter(pk=active_block.pk).exists()
    assert "Deleted 1 expired throttle records" in output.getvalue()


def test_cleanup_command_does_not_delete_throttle_refreshed_after_selection(
    settings, monkeypatch
):
    now = timezone.now()
    refreshed = LoginThrottle.objects.create(
        identifier_hash="d" * 64,
        window_started_at=now
        - timedelta(
            seconds=max(
                settings.LOGIN_FAILURE_WINDOW_SECONDS, settings.OTP_IP_WINDOW_SECONDS
            )
            + 1
        ),
    )
    original_delete = QuerySet.delete

    def refresh_before_delete(queryset):
        LoginThrottle.objects.filter(pk=refreshed.pk).update(
            window_started_at=timezone.now()
        )
        return original_delete(queryset)

    monkeypatch.setattr(QuerySet, "delete", refresh_before_delete)

    call_command("cleanup_login_throttles", batch_size=1, stdout=StringIO())

    refreshed.refresh_from_db()
    assert refreshed.window_started_at > now


def test_cleanup_command_rejects_unbounded_batch_size():
    command = Command()

    with pytest.raises(SystemExit) as error:
        command.run_from_argv(
            ["manage.py", "cleanup_login_throttles", "--batch-size", "5001"]
        )

    assert error.value.code == 1
