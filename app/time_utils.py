"""
time_utils.py

Resolves relative expressions and fixed UTC times for both backends.

Grammar supported (matches prometheus-fundamentals.md's "Time Expression
Grammar" and opensearch-fundamentals.md's "Date Math" table -- both describe
the same shape, so there is deliberately only one parser, not one per
backend):

    now
    now-<N><unit>          unit in s|m|h|d|w
    now/d                   round down to the start of the current UTC day
    now-<N><unit>/d         resolve the offset first, then round down
    2026-12-13T13:00:34Z    fixed UTC instant
    2026-12-13T13:00:34Z-5m fixed UTC instant with a signed offset (s, m, h, d, w)

Also parses the contract's `step` field (e.g. "60s", "5m") into an integer
number of seconds, and resolves a single instant timestamp for
`query_type: "instant"` results (as opposed to a `from`/`to` range).
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_RELATIVE_RE = re.compile(r"^now(?:-(\d+)([smhdw]))?(?:/(d))?$")
_FIXED_RE = re.compile(
    r"(?P<anchor>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z)"
    r"(?:(?P<amount>[+-][0-9]+)(?P<unit>[smhdw]))?"
)
_DURATION_RE = re.compile(r"^(\d+)(ms|s|m|h|d|w)$")

_UNIT_SECONDS = {
    "ms": 0.001,
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


class TimeParseError(ValueError):
    """Raised when a time expression doesn't match any supported format."""


def resolve_relative_time(expr: str, reference: datetime = None) -> datetime:
    """
    Resolve one time expression (e.g. "now", "now-1h", "now/d",
    "now-1h/d") into an absolute UTC datetime.

    reference: the "now" instant to resolve against. Defaults to the real
    current time. Passing a fixed reference lets multiple expressions in the
    same request (e.g. a contract's `from` and `to`, or `from`/`to` across
    two results being compared) resolve against the *same* instant rather
    than two slightly different calls to datetime.now() microseconds apart.
    """
    if reference is None:
        reference = datetime.now(timezone.utc)

    m = _RELATIVE_RE.fullmatch(expr.strip().lower()) if isinstance(expr, str) else None
    if not m:
        raise TimeParseError(
            f"Unrecognized time expression: {expr!r}. Expected 'now', "
            f"'now-<N><unit>' (unit in s/m/h/d/w), optionally suffixed with "
            f"'/d' to round down to the start of the day."
        )

    amount, unit, round_day = m.group(1), m.group(2), m.group(3)
    resolved = reference
    if amount is not None:
        try:
            resolved += _offset(f"-{amount}", unit)
        except OverflowError as exc:
            raise TimeParseError("Relative time is outside the supported range.") from exc

    if round_day:
        resolved = resolved.replace(hour=0, minute=0, second=0, microsecond=0)

    return resolved


def _offset(amount: str, unit: str) -> timedelta:
    try:
        return timedelta(seconds=int(amount) * _UNIT_SECONDS[unit])
    except (ValueError, OverflowError) as exc:
        raise TimeParseError("Time offset is outside the supported range.") from exc


@dataclass(frozen=True)
class FixedTime:
    instant: datetime
    anchor: str
    has_offset: bool


def parse_fixed_time(expr: str) -> FixedTime | None:
    """Parse a fixed UTC expression, preserving its source anchor for validation."""
    match = _FIXED_RE.fullmatch(expr.strip()) if isinstance(expr, str) else None
    if match is None:
        return None
    anchor, amount, unit = match.group("anchor", "amount", "unit")
    try:
        instant = datetime.fromisoformat(anchor[:-1] + "+00:00")
        if amount is not None:
            instant += _offset(amount, unit)
    except (ValueError, OverflowError) as exc:
        raise TimeParseError(f"Invalid fixed UTC time expression: {expr!r}.") from exc
    return FixedTime(instant, anchor, amount is not None)


def has_exact_utc_literal(text: str) -> bool:
    """Whether text supplies a standalone, parseable UTC instant."""
    for match in _FIXED_RE.finditer(text):
        before, after = text[max(0, match.start() - 1):match.start()], text[match.end():match.end() + 1]
        if match["amount"] or any(ch.isalnum() or ch in "_+-/" for ch in before + after):
            continue
        try:
            if parse_fixed_time(match[0]) is not None:
                return True
        except TimeParseError:
            continue
    return False


def resolve_time(expr: str, reference: datetime = None, *, allow_legacy_iso: bool = False) -> datetime:
    """Resolve fixed and relative expressions, preserving OpenSearch's legacy ISO bounds."""
    fixed = parse_fixed_time(expr)
    if fixed is not None:
        return fixed.instant
    if allow_legacy_iso and isinstance(expr, str) and not expr.strip().lower().startswith("now"):
        try:
            instant = datetime.fromisoformat(expr.strip().replace("Z", "+00:00").replace("z", "+00:00"))
            return instant.replace(tzinfo=timezone.utc) if instant.tzinfo is None else instant.astimezone(timezone.utc)
        except (ValueError, OverflowError) as exc:
            raise TimeParseError(f"Invalid ISO-8601 time: {expr!r}.") from exc
    try:
        return resolve_relative_time(expr, reference=reference)
    except (TimeParseError, OverflowError) as exc:
        raise TimeParseError(f"Invalid time expression: {expr!r}. Use a supported 'now' expression or an exact UTC "
                             "timestamp with an optional signed offset.") from exc


def resolve_instant(time_expr: str, reference: datetime = None) -> datetime:
    """Resolve a single instant expression (contract's `time` field for
    `query_type: "instant"`). Thin, named wrapper around
    resolve_time so call sites read clearly regardless of whether
    they're resolving one instant or a range."""
    return resolve_time(time_expr, reference=reference)


def parse_step_seconds(step_expr: str) -> int:
    """
    Parse a step duration like "60s", "5m", "1h" into an integer number of
    seconds. Both Prometheus's query_range API and OpenSearch's
    date_histogram fixed_interval accept duration strings directly, but our
    normalized output records step as a plain integer -- chart libraries
    want a number, not a string.
    """
    step_expr = step_expr.strip().lower()
    m = _DURATION_RE.match(step_expr)
    if not m:
        raise TimeParseError(
            f"Unrecognized step expression: {step_expr!r}. "
            f"Expected e.g. '30s', '60s', '5m', '1h'."
        )
    amount, unit = m.group(1), m.group(2)
    seconds = int(amount) * _UNIT_SECONDS[unit]
    if seconds < 1:
        raise TimeParseError(
            f"Step resolves to less than 1 second ({step_expr!r}); "
            f"neither backend accepts a sub-second step here."
        )
    return int(seconds)


def resolve_time_range(time_range: dict) -> dict:
    """
    Takes the contract's {"from": "...", "to": "...", "step": "..."} and
    returns {"start": datetime, "end": datetime, "step_seconds": int}, with
    from/to resolved against the SAME reference instant.
    """
    reference = datetime.now(timezone.utc)
    start = resolve_time(time_range["from"], reference=reference)
    end = resolve_time(time_range["to"], reference=reference)
    step_seconds = parse_step_seconds(time_range["step"])

    if start >= end:
        raise TimeParseError(
            f"Resolved start ({start.isoformat()}) is not before "
            f"end ({end.isoformat()}) -- check the 'from'/'to' values."
        )

    return {"start": start, "end": end, "step_seconds": step_seconds}


def cap_step_for_max_points(start: datetime, end: datetime, step_seconds: int,
                             max_points: int = 11_000) -> tuple[int, bool]:
    """
    If the requested step would produce more than max_points samples over
    [start, end], widen it just enough to fit -- computed *before* the
    request goes out, rather than reacting to a backend's "too many
    samples"/"too many buckets" rejection after the fact. Prometheus's own
    default query.max-samples-related guidance is the origin of the 11,000
    default; the same cap is a sane guard for OpenSearch date_histogram
    buckets too, since an unbounded bucket count is exactly as damaging to a
    frontend chart regardless of which backend produced it.

    Returns (effective_step_seconds, was_widened).
    """
    total_seconds = (end - start).total_seconds()
    if step_seconds <= 0:
        return step_seconds, False
    point_count = total_seconds / step_seconds
    if point_count <= max_points:
        return step_seconds, False

    widened = int((total_seconds / max_points) + 1)
    return max(widened, step_seconds), True


if __name__ == "__main__":
    # Quick self-check, run directly: python3 time_utils.py
    fixed_now = datetime(2026, 8, 1, 12, 30, 0, tzinfo=timezone.utc)

    assert resolve_relative_time("now", reference=fixed_now) == fixed_now
    assert resolve_relative_time("now-1h", reference=fixed_now) == fixed_now - timedelta(hours=1)
    assert resolve_relative_time("now-15m", reference=fixed_now) == fixed_now - timedelta(minutes=15)
    assert resolve_relative_time("now-7d", reference=fixed_now) == fixed_now - timedelta(days=7)
    assert resolve_relative_time("now/d", reference=fixed_now) == datetime(2026, 8, 1, tzinfo=timezone.utc)
    assert resolve_relative_time("now-1d/d", reference=fixed_now) == datetime(2026, 7, 31, tzinfo=timezone.utc)
    assert parse_step_seconds("60s") == 60
    assert parse_step_seconds("5m") == 300
    assert parse_step_seconds("1h") == 3600

    resolved = resolve_time_range({"from": "now-1h", "to": "now", "step": "60s"})
    assert resolved["step_seconds"] == 60
    assert (resolved["end"] - resolved["start"]) == timedelta(hours=1)

    eff, widened = cap_step_for_max_points(
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 2, 1, tzinfo=timezone.utc),
        step_seconds=1,
        max_points=1000,
    )
    assert widened and eff > 1

    try:
        resolve_relative_time("yesterday", reference=fixed_now)
        raise SystemExit("FAILED: should have raised TimeParseError")
    except TimeParseError:
        pass

    print("time_utils.py: all self-checks passed")
