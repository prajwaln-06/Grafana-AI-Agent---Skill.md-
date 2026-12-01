"""Typed errors for the event-correlation workflow.

Every error carries a stable machine-readable `code` so callers can tell an
invalid input (a data problem) from a valid empty result.
"""
from __future__ import annotations


class EventCorrelationError(ValueError):
    code = "event_correlation_error"

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        if code:
            self.code = code


class InvalidRecordError(EventCorrelationError):
    """A source record or fixture row is missing a required field or has a bad value."""
    code = "invalid_record"


class InvalidTimestampError(InvalidRecordError):
    """A bad timestamp is a kind of invalid record."""
    code = "invalid_timestamp"


class DatasetScopeError(EventCorrelationError):
    code = "dataset_scope_mismatch"


class UnknownFieldError(EventCorrelationError):
    code = "unknown_field"
