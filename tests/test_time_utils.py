from datetime import datetime, timedelta, timezone

import pytest

from app.time_utils import (
    TimeParseError,
    cap_step_for_max_points,
    parse_step_seconds,
    resolve_instant,
    resolve_relative_time,
    resolve_time,
    resolve_time_range,
)

FIXED_NOW = datetime(2026, 8, 1, 12, 30, 0, tzinfo=timezone.utc)


def test_resolve_now():
    assert resolve_relative_time("now", reference=FIXED_NOW) == FIXED_NOW


@pytest.mark.parametrize("expr,delta", [
    ("now-1h", timedelta(hours=1)),
    ("now-15m", timedelta(minutes=15)),
    ("now-30s", timedelta(seconds=30)),
    ("now-7d", timedelta(days=7)),
    ("now-2w", timedelta(weeks=2)),
])
def test_resolve_relative_offsets(expr, delta):
    assert resolve_relative_time(expr, reference=FIXED_NOW) == FIXED_NOW - delta


def test_resolve_day_rounding():
    assert resolve_relative_time("now/d", reference=FIXED_NOW) == datetime(2026, 8, 1, tzinfo=timezone.utc)


def test_resolve_offset_then_day_rounding():
    assert resolve_relative_time("now-1d/d", reference=FIXED_NOW) == datetime(2026, 7, 31, tzinfo=timezone.utc)


def test_unrecognized_expression_raises():
    with pytest.raises(TimeParseError):
        resolve_relative_time("yesterday", reference=FIXED_NOW)


def test_unrecognized_unit_raises():
    with pytest.raises(TimeParseError):
        resolve_relative_time("now-5x", reference=FIXED_NOW)


@pytest.mark.parametrize("expression, expected", [
    ("2026-12-13T13:00:34Z", "2026-12-13T13:00:34+00:00"),
    ("2026-12-13T13:00:34.125Z+2s", "2026-12-13T13:00:36.125000+00:00"),
    ("2026-12-13T00:00:34Z-5m", "2026-12-12T23:55:34+00:00"),
    ("2026-01-01T00:00:00Z-1h", "2025-12-31T23:00:00+00:00"),
    ("2028-02-28T23:59:59Z+1d", "2028-02-29T23:59:59+00:00"),
    ("2026-12-13T00:00:00Z+1w", "2026-12-20T00:00:00+00:00"),
])
def test_fixed_time_and_offsets(expression, expected):
    instant = datetime.fromisoformat(expected)
    assert resolve_time(expression, reference=FIXED_NOW) == instant
    assert resolve_instant(expression) == instant
    with pytest.raises(TimeParseError):
        resolve_relative_time(expression, reference=FIXED_NOW)


@pytest.mark.parametrize("expression", [
    "2026-02-29T13:00:34Z", "2026-12-13T24:00:00Z", "2026-12-13T13:00:34",
    "2026-12-13T13:00:34+00:00", "2026-12-13T13:00:34Z-1M", "2026-12-13T13:00:34Z-1ms",
    "2026-12-13T13:00:34Z-1h/d", "2026-12-13T13:00:34Z-1m+4s",
    "0001-01-01T00:00:00Z-1s", "9999-12-31T23:59:59Z+1s", "now-999999999999999999d",
])
def test_invalid_fixed_time_raise_parse_error(expression):
    with pytest.raises(TimeParseError):
        resolve_time(expression)


def test_anchored_fixed_range_resolves_before_execution():
    end = "2026-12-01T00:01:00Z"
    resolved = resolve_time_range({"from": end + "-5m", "to": end, "step": "15s"})
    assert resolved == {"start": datetime(2026, 11, 30, 23, 56, tzinfo=timezone.utc),
                        "end": datetime(2026, 12, 1, 0, 1, tzinfo=timezone.utc), "step_seconds": 15}
    with pytest.raises(TimeParseError):
        resolve_time_range({"from": end + "+1s", "to": end, "step": "15s"})


@pytest.mark.parametrize("expr,seconds", [("30s", 30), ("60s", 60), ("5m", 300), ("1h", 3600)])
def test_parse_step_seconds(expr, seconds):
    assert parse_step_seconds(expr) == seconds


def test_parse_step_seconds_invalid():
    with pytest.raises(TimeParseError):
        parse_step_seconds("not-a-duration")


def test_resolve_time_range_happy_path():
    resolved = resolve_time_range({"from": "now-1h", "to": "now", "step": "60s"})
    assert resolved["step_seconds"] == 60
    assert (resolved["end"] - resolved["start"]) == timedelta(hours=1)


def test_resolve_time_range_start_not_before_end_raises():
    with pytest.raises(TimeParseError):
        resolve_time_range({"from": "now", "to": "now-1h", "step": "60s"})


def test_cap_step_widens_when_over_budget():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = datetime(2026, 2, 1, tzinfo=timezone.utc)
    step, widened = cap_step_for_max_points(start, end, step_seconds=1, max_points=1000)
    assert widened is True
    assert step > 1
    assert (end - start).total_seconds() / step <= 1000


def test_cap_step_leaves_reasonable_step_alone():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = datetime(2026, 1, 1, 1, 0, 0, tzinfo=timezone.utc)
    step, widened = cap_step_for_max_points(start, end, step_seconds=60, max_points=11_000)
    assert widened is False
    assert step == 60
