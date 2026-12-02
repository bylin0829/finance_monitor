from datetime import UTC, datetime

import pytest

from finance_monitor.clock import TAIPEI, to_utc, utc_now


def test_utc_now_is_aware_utc():
    assert utc_now().tzinfo is UTC


def test_to_utc_converts_taipei_time():
    taipei_close = datetime(2026, 12, 1, 13, 30, tzinfo=TAIPEI)
    assert to_utc(taipei_close) == datetime(2026, 12, 1, 5, 30, tzinfo=UTC)


def test_to_utc_rejects_naive_datetime():
    with pytest.raises(ValueError):
        to_utc(datetime(2026, 12, 1, 13, 30))  # noqa: DTZ001
