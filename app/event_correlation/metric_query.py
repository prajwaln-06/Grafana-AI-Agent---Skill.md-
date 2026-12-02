"""Metric query skill (skill 6): elevated port congestion around an event.

The workflow generates the document's PromQL,

    congestion_rxcongestion_cassini_blockedpercentage{location="<Port>"} > 75

and runs it through the EXISTING `app.prometheus_client.query_range` (no second HTTP
client) over `EventTimestamp - 5 minutes` through `EventTimestamp`. Every returned
point is then re-checked in Python with the rules in `rules.py`: the sample time must
lie in the inclusive window and the value must be strictly greater than 75. The backend
filter is a narrowing step only; Python is the authority.

Design assumptions (stated, tested, and repeated in the evidence output)
-------------------------------------------------------------------------
A1  `query_range` returns EVALUATION timestamps on the step grid, not raw sample
    timestamps. The workflow treats a returned timestamp as the sample time, which is
    exact only when the series is sampled at least once per step and Prometheus has no
    carry-forward to apply. Prometheus's lookback (default 5 minutes) can carry an older
    sample forward to a later evaluation time; that cannot be detected from a range
    response, so it is reported as a limitation (`TIMESTAMP_SEMANTICS_NOTE`).
A2  `start` is the lower window bound and `end` is the upper bound, and the step must
    divide the 5-minute window exactly, so BOTH boundary instants are evaluation points.
    The default step is 60 s (`DEFAULT_STEP_SECONDS`); a step that does not divide the
    window is rejected rather than silently leaving the upper bound unevaluated.
A3  If the existing client widened the step (`step_widened`) the grid no longer contains
    the window bounds and samples may be skipped, so the evidence is unreliable. The stage
    FAILS with code `step_widened` (with the execution kept for diagnostics) instead of
    reporting findings, or an apparent absence, from a coarser grid.
A4  Cluster scope is dataset metadata. No `cluster` label is added to the PromQL or
    assumed on series; the backend is assumed to be scoped to the exercise cluster by
    configuration, which this module cannot verify.

Never raises for source problems: they are returned as a `StageFailure`. A successful
empty response is a valid result (`MetricFetchResult.series == ()`), not a failure.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from app import prometheus_client
from app.config import Settings
from app.event_correlation.dataset import DatasetContext
from app.event_correlation.errors import EventCorrelationError, InvalidRecordError
from app.event_correlation.models import MetricEvidence, MetricSample, SlingshotEvent, StageFailure
from app.event_correlation.rules import (
    ELEVATED_THRESHOLD, METRIC_NAME, METRIC_WINDOW, is_elevated, metric_window, metric_window_comparison,
)
from app.event_correlation.timeutil import format_utc
from app.opensearch_catalog.redaction import RedactionPolicy, safe_diagnostic

STAGE = "metric_query"
DEFAULT_STEP_SECONDS = 60
MAX_SERIES = 200            # more series than this at one port is not a sensible result; fail, don't truncate
MAX_POINTS_PER_SERIES = 1000

SUCCESS = "success"
EMPTY = "empty_result"
NOT_EXECUTED = "not_executed"
OK_STATUSES = frozenset({SUCCESS, EMPTY})

TIMESTAMP_SEMANTICS = "evaluation_time"
TIMESTAMP_SEMANTICS_NOTE = (
    "query_range returns evaluation timestamps on the step grid, not raw sample timestamps. A returned "
    "timestamp is treated as the sample time; Prometheus may carry an older sample forward (default lookback "
    "5 minutes) to a later evaluation time, which cannot be detected from the response.")


class MetricQueryError(EventCorrelationError):
    code = "invalid_metric_request"


# ---- ports ------------------------------------------------------------------------


class MetricPort(Protocol):
    """Where range queries go. The production port wraps the existing Prometheus client."""
    endpoint: str
    redaction_policy: RedactionPolicy

    def query_range(self, promql: str, start: datetime, end: datetime,
                    step_seconds: int) -> prometheus_client.ExecutionOutcome: ...


def _strip_credentials(url: str) -> str:
    """The endpoint is echoed in the evidence; never echo credentials embedded in the URL."""
    try:
        parts = urlsplit(url)
        if parts.username is None and parts.password is None:
            return url
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    except ValueError:
        return "[unparseable endpoint]"


class PrometheusClientPort:
    """The production port: `prometheus_client.query_range` with the app settings."""

    def __init__(self, settings: Settings):
        self._s = settings
        self.endpoint = _strip_credentials(settings.prometheus_url)
        self.redaction_policy = RedactionPolicy(mask_usernames=settings.opensearch_redact_usernames,
                                                ip_mode=settings.opensearch_redact_ip_mode)

    def query_range(self, promql: str, start: datetime, end: datetime,
                    step_seconds: int) -> prometheus_client.ExecutionOutcome:
        return prometheus_client.query_range(self._s.prometheus_url, promql, start, end, step_seconds,
                                             timeout=self._s.prometheus_timeout_seconds)


# ---- query generation -------------------------------------------------------------

_FORBIDDEN_CONTROL = {chr(c) for c in range(0x20)} | {chr(0x7F)}


def escape_label_value(value: str) -> str:
    """Escape a label value for a double-quoted PromQL string. Control characters are rejected
    (not escaped): a port name never legitimately contains one."""
    if not isinstance(value, str) or not value.strip():
        raise MetricQueryError("the port (location) must be a non-empty string")
    if any(ch in _FORBIDDEN_CONTROL for ch in value):
        raise MetricQueryError("the port (location) contains a control character; no query was generated")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def build_promql(port: str) -> str:
    """The document's expression, with `location` equal to the COMPLETE event Port."""
    return f'{METRIC_NAME}{{location="{escape_label_value(port)}"}} > {ELEVATED_THRESHOLD}'


@dataclass(frozen=True)
class GeneratedMetricQuery:
    stage: str
    promql: str
    port: str
    start: datetime
    end: datetime
    step_seconds: int
    dataset: DatasetContext
    purpose: str
    executed: bool = False  # True only once the port was actually called

    def as_dict(self) -> dict:
        return {"stage": self.stage, "data_source": "prometheus", "metric": METRIC_NAME,
                "cluster": self.dataset.cluster, "purpose": self.purpose, "query": self.promql,
                "query_type": "range",
                "time_range": {"start": format_utc(self.start), "end": format_utc(self.end),
                               "step_seconds": self.step_seconds},
                "executed": self.executed}


def build_metric_query(dataset: DatasetContext, event: SlingshotEvent, *,
                       step_seconds: int = DEFAULT_STEP_SECONDS) -> GeneratedMetricQuery:
    event.dataset.require_same(dataset, "event")
    if isinstance(step_seconds, bool) or not isinstance(step_seconds, int) or step_seconds <= 0:
        raise MetricQueryError("step_seconds must be a positive integer")
    window_seconds = int(METRIC_WINDOW.total_seconds())
    if window_seconds % step_seconds:
        raise MetricQueryError(
            f"step_seconds={step_seconds} does not divide the {window_seconds}s window, so the upper bound "
            "(the event time) would not be an evaluation point")
    start, end = metric_window(event.event_timestamp)
    return GeneratedMetricQuery(
        stage=STAGE, promql=build_promql(event.port), port=event.port, start=start, end=end,
        step_seconds=step_seconds, dataset=dataset,
        purpose=f"elevated (> {ELEVATED_THRESHOLD}) {METRIC_NAME} on location {event.port!r} from "
                f"EventTimestamp - 5 minutes through EventTimestamp (both inclusive)")


# ---- results ----------------------------------------------------------------------


@dataclass(frozen=True)
class MetricExecution:
    query: GeneratedMetricQuery
    status: str
    error: str | None = None
    step_widened: bool = False
    block: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in OK_STATUSES


@dataclass(frozen=True)
class MetricExclusion:
    """A returned point (or whole series) the Python re-check did not accept as evidence."""
    labels: tuple[tuple[str, str], ...]
    reason: str  # outside_window | not_elevated | location_mismatch | metric_name_mismatch
    timestamp: datetime | None = None
    value: float | None = None

    def as_dict(self) -> dict:
        return {"labels": dict(self.labels), "reason": self.reason,
                "timestamp": None if self.timestamp is None else format_utc(self.timestamp), "value": self.value}


@dataclass(frozen=True)
class MetricSeriesEvidence:
    """One returned series with its full label set. Series are never merged."""
    labels: tuple[tuple[str, str], ...]
    evidence: tuple[MetricEvidence, ...]

    def as_dict(self) -> dict:
        return {"labels": dict(self.labels),
                "samples": [{"timestamp": format_utc(e.sample.timestamp), "value": e.sample.value,
                             "elevated": e.elevated, "time_comparison": e.comparison.as_dict()}
                            for e in self.evidence]}


@dataclass(frozen=True)
class MetricFetchResult:
    failure: StageFailure | None
    series: tuple[MetricSeriesEvidence, ...] = ()
    exclusions: tuple[MetricExclusion, ...] = ()
    execution: MetricExecution | None = None
    points_considered: int = 0

    @property
    def ok(self) -> bool:
        return self.failure is None

    @property
    def evidence(self) -> tuple[MetricEvidence, ...]:
        return tuple(e for s in self.series for e in s.evidence)


# ---- response validation and evaluation ---------------------------------------------


def _epoch_to_utc(value: Any) -> datetime:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise InvalidRecordError(f"sample timestamp must be a finite number of epoch seconds, got {value!r}")
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise InvalidRecordError(f"sample timestamp {value!r} is out of range") from exc


def _parse_matrix(data: Any, dataset: DatasetContext) -> list[tuple[dict[str, str], list[MetricSample]]]:
    """Strictly validate a `matrix` payload. Raises InvalidRecordError describing the first problem.
    A missing or non-matrix payload is malformed, never 'empty'."""
    if not isinstance(data, dict):
        raise InvalidRecordError("`data` is not an object")
    if data.get("resultType") != "matrix":
        raise InvalidRecordError(f"`data.resultType` must be 'matrix', got {data.get('resultType')!r}")
    result = data.get("result")
    if not isinstance(result, list):
        raise InvalidRecordError("`data.result` must be an array")
    if len(result) > MAX_SERIES:
        raise InvalidRecordError(f"{len(result)} series returned for one port (limit {MAX_SERIES}); not truncated")
    out: list[tuple[dict[str, str], list[MetricSample]]] = []
    seen: set[tuple[tuple[str, str], ...]] = set()
    for i, item in enumerate(result):
        if not isinstance(item, dict):
            raise InvalidRecordError(f"series #{i} is not an object")
        labels = item.get("metric")
        if not isinstance(labels, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                    for k, v in labels.items()):
            raise InvalidRecordError(f"series #{i}: `metric` must be an object of string labels")
        if not isinstance(labels.get("location"), str) or not labels["location"].strip():
            raise InvalidRecordError(f"series #{i}: missing required label 'location'")
        key = tuple(sorted(labels.items()))
        if key in seen:
            raise InvalidRecordError(f"series #{i}: duplicate label set {dict(key)!r}")
        seen.add(key)
        values = item.get("values")
        if not isinstance(values, list):
            raise InvalidRecordError(f"series #{i}: `values` must be an array")
        if len(values) > MAX_POINTS_PER_SERIES:
            raise InvalidRecordError(f"series #{i}: {len(values)} points (limit {MAX_POINTS_PER_SERIES})")
        samples: list[MetricSample] = []
        for j, pair in enumerate(values):
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise InvalidRecordError(f"series #{i} point #{j}: expected [timestamp, value]")
            if not isinstance(pair[1], (str, int, float)) or isinstance(pair[1], bool):
                raise InvalidRecordError(f"series #{i} point #{j}: value must be a number or numeric string")
            samples.append(MetricSample.build(dataset, labels.get("__name__", METRIC_NAME), labels,
                                              _epoch_to_utc(pair[0]), pair[1]))
        out.append((dict(labels), samples))
    return out


def evaluate_series(parsed: list[tuple[dict[str, str], list[MetricSample]]], port: str,
                    event_time: datetime) -> tuple[tuple[MetricSeriesEvidence, ...], tuple[MetricExclusion, ...], int]:
    """Apply the document's rules to parsed points. Pure and deterministic; no source access.

    A point is evidence only if its series has `location == port` exactly, the metric is the
    documented one, its timestamp is inside the inclusive window and its value is strictly > 75.
    Series are kept apart by their full label set; nothing is aggregated or averaged."""
    series_out: list[MetricSeriesEvidence] = []
    exclusions: list[MetricExclusion] = []
    considered = 0
    for labels, samples in sorted(parsed, key=lambda p: tuple(sorted(p[0].items()))):
        key = tuple(sorted(labels.items()))
        considered += len(samples)
        if labels["location"] != port:
            exclusions.append(MetricExclusion(key, "location_mismatch"))
            continue
        if labels.get("__name__", METRIC_NAME) != METRIC_NAME:
            exclusions.append(MetricExclusion(key, "metric_name_mismatch"))
            continue
        kept: list[MetricEvidence] = []
        for s in sorted(samples, key=lambda s: s.timestamp):
            cmp_ = metric_window_comparison(s.timestamp, event_time)
            if not cmp_.satisfied:
                exclusions.append(MetricExclusion(key, "outside_window", s.timestamp, s.value))
            elif not is_elevated(s.value):
                exclusions.append(MetricExclusion(key, "not_elevated", s.timestamp, s.value))
            else:
                kept.append(MetricEvidence(sample=s, comparison=cmp_, elevated=True))
        if kept:
            series_out.append(MetricSeriesEvidence(labels=key, evidence=tuple(kept)))
    return tuple(series_out), tuple(exclusions), considered


# ---- fetch --------------------------------------------------------------------------


def _now() -> str:
    return format_utc(datetime.now(timezone.utc))


def fetch_metric(port: MetricPort, dataset: DatasetContext, event: SlingshotEvent, *,
                 step_seconds: int = DEFAULT_STEP_SECONDS) -> MetricFetchResult:
    """Generate, execute and evaluate the metric query for one event. Zero elevated samples is a
    successful result; a source failure or a malformed response is a StageFailure."""
    policy = port.redaction_policy

    def fail(code: str, message: str, execution: MetricExecution | None = None) -> MetricFetchResult:
        return MetricFetchResult(failure=StageFailure(STAGE, code, message), execution=execution)

    try:
        query = build_metric_query(dataset, event, step_seconds=step_seconds)
    except EventCorrelationError as exc:
        return fail(exc.code, str(exc))

    resolved = {"start": format_utc(query.start), "end": format_utc(query.end),
                "step_seconds": query.step_seconds}

    def block(status: str, error: str | None = None, extra: dict | None = None) -> dict:
        out = {"execution_status": status, "resolved_time_range": resolved, "endpoint": port.endpoint,
               "fetched_at": _now(), "result_type": "matrix"}
        if error is not None:
            out["error"] = error
        if extra:
            out["metadata"] = extra
        return out

    executed = replace(query, executed=True)  # from here the port is called
    try:
        outcome = port.query_range(query.promql, query.start, query.end, query.step_seconds)
    except Exception as exc:  # noqa: BLE001 -- the client can raise on a non-object JSON body; that is a source failure
        msg = safe_diagnostic(f"metric query call failed: {exc}", policy)
        ex = MetricExecution(executed, "endpoint_error", msg, block=block("endpoint_error", msg))
        return fail("endpoint_error", msg or "", ex)

    status = outcome.status
    if status not in OK_STATUSES:
        code = status if status in ("endpoint_unreachable", "endpoint_error", "timeout") else "endpoint_error"
        msg = safe_diagnostic(outcome.error or f"unrecognised execution status {status!r}", policy)
        ex = MetricExecution(executed, code, msg, bool(outcome.step_widened), block(code, msg))
        return fail(code, msg or "", ex)

    widened = bool(outcome.step_widened)
    try:
        parsed = _parse_matrix(outcome.raw_data, dataset)
    except InvalidRecordError as exc:
        msg = safe_diagnostic(f"The metric response was malformed: {exc}", policy)
        ex = MetricExecution(executed, "endpoint_error", msg, widened, block("endpoint_error", msg))
        return fail("endpoint_error", msg or "", ex)
    if status == EMPTY and parsed:
        msg = "The metric response was malformed: reported empty but contains series"
        ex = MetricExecution(executed, "endpoint_error", msg, widened, block("endpoint_error", msg))
        return fail("endpoint_error", msg, ex)
    if status == SUCCESS and not parsed:
        msg = "The metric response was malformed: reported success but contains no series"
        ex = MetricExecution(executed, "endpoint_error", msg, widened, block("endpoint_error", msg))
        return fail("endpoint_error", msg, ex)

    series, exclusions, considered = evaluate_series(parsed, event.port, event.event_timestamp)
    meta = {"step_seconds_requested": query.step_seconds, "step_widened": widened,
            "timestamp_semantics": TIMESTAMP_SEMANTICS,
            "series_returned": len(parsed), "points_returned": considered,
            "series_with_evidence": len(series), "evidence_points": sum(len(s.evidence) for s in series),
            "excluded_points": len(exclusions)}
    final_status = SUCCESS if series else EMPTY
    execution = MetricExecution(executed, final_status, None, widened, block(final_status, None, meta))
    if widened:
        return fail("step_widened",
                    "the Prometheus client widened the query step, so the window bounds are no longer "
                    "evaluation points and samples may have been skipped; the metric evidence is not reliable",
                    execution)
    return MetricFetchResult(failure=None, series=series, exclusions=exclusions, execution=execution,
                             points_considered=considered)
