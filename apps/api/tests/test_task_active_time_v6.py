from datetime import UTC, datetime, timedelta

import pytest

from src.openship.runs.tasks.allowances import active_deadline
from src.openship.runs.tasks.v6_clock import elapsed_active_ms


def test_wait_does_not_spend_active_time():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    deadline = active_deadline(start, active_ms=0)
    resumed = active_deadline(start + timedelta(hours=23), active_ms=0)
    assert deadline == start + timedelta(hours=24)
    assert resumed == start + timedelta(hours=47)


def test_active_elapsed_rounds_up_fractional_milliseconds():
    started = datetime(2026, 1, 1, tzinfo=UTC)
    assert elapsed_active_ms(started, started + timedelta(microseconds=1)) == 1


def test_backward_time_refuses_to_close_and_does_not_charge():
    started = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="before interval start"):
        elapsed_active_ms(started, started - timedelta(microseconds=1))
