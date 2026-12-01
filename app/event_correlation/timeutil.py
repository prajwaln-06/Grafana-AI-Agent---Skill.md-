"""Strict UTC timestamp handling.

The mentor document states all synthetic timestamps are UTC (written with a
trailing `Z`). A timestamp is accepted only if it is an ISO-8601 string that
carries an explicit UTC designator (`Z` or `+00:00`). Naive values and non-UTC
offsets are rejected rather than guessed at.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.event_correlation.errors import InvalidTimestampError


def parse_utc(value: Any, field: str = "timestamp") -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise InvalidTimestampError(f"{field}: datetime must be timezone-aware UTC")
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise InvalidTimestampError(f"{field}: expected an ISO-8601 UTC string, got {value!r}")
    text = value.strip()
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
    except ValueError as exc:
        raise InvalidTimestampError(f"{field}: not an ISO-8601 timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        raise InvalidTimestampError(f"{field}: timestamp has no UTC designator (Z): {value!r}")
    if dt.utcoffset() != timedelta(0):
        raise InvalidTimestampError(f"{field}: timestamp is not UTC: {value!r}")
    return dt.astimezone(timezone.utc)


def format_utc(dt: datetime) -> str:
    """Render as `YYYY-MM-DDTHH:MM:SSZ` (fractional seconds kept only if present).

    Like `parse_utc`, rejects naive and non-UTC datetimes; it never assumes local time.
    """
    if not isinstance(dt, datetime):
        raise InvalidTimestampError(f"expected a datetime, got {dt!r}")
    if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
        raise InvalidTimestampError(f"datetime must be timezone-aware UTC, got {dt!r}")
    dt = dt.astimezone(timezone.utc)
    base = dt.strftime("%Y-%m-%dT%H:%M:%S")
    if dt.microsecond:
        base += f".{dt.microsecond:06d}".rstrip("0")
    return base + "Z"
