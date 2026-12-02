"""The mentor document's time and threshold rules, defined exactly once.

Nothing else in the package may re-implement these comparisons; an LLM never
decides them.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.event_correlation.models import TimeComparison

# Metric evidence rules (document, "Metric evidence").
METRIC_NAME = "congestion_rxcongestion_cassini_blockedpercentage"
ELEVATED_THRESHOLD = 75
METRIC_WINDOW = timedelta(minutes=5)


def half_open_contains(start: datetime, instant: datetime, end: datetime) -> bool:
    """`start <= instant < end`.

    Used for topology validity (`valid_from <= EventTimestamp < valid_until`)
    and job overlap (`start_time <= EventTimestamp < end_time`).
    """
    return start <= instant < end


def metric_window(event_time: datetime) -> tuple[datetime, datetime]:
    """`(EventTimestamp - 5 minutes, EventTimestamp)`, both bounds inclusive."""
    return event_time - METRIC_WINDOW, event_time


def in_metric_window(sample_time: datetime, event_time: datetime) -> bool:
    lower, upper = metric_window(event_time)
    return lower <= sample_time <= upper


def is_elevated(value: float) -> bool:
    """Strictly `value > 75`; exactly 75 is not elevated."""
    return value > ELEVATED_THRESHOLD


def half_open_comparison(subject: str, rule: str, start: datetime, instant: datetime,
                         end: datetime) -> TimeComparison:
    return TimeComparison(subject=subject, rule=rule, instant=instant, lower=start, upper=end,
                          lower_inclusive=True, upper_inclusive=False,
                          satisfied=half_open_contains(start, instant, end))


def metric_window_comparison(sample_time: datetime, event_time: datetime, *,
                             subject: str = "metric sample timestamp",
                             rule: str = "EventTimestamp - 5 minutes <= sample_timestamp <= EventTimestamp"
                             ) -> TimeComparison:
    """The same inclusive window rule; `subject`/`rule` only relabel what is compared (a source sample
    time or a query evaluation time) so the evidence never mislabels one as the other."""
    lower, upper = metric_window(event_time)
    return TimeComparison(subject=subject,
                          rule=rule,
                          instant=sample_time, lower=lower, upper=upper,
                          lower_inclusive=True, upper_inclusive=True,
                          satisfied=in_metric_window(sample_time, event_time))
