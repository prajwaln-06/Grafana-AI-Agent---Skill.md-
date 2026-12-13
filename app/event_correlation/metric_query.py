"""Retrieve Prometheus source samples with an instant range-vector query."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
import json
import math
import re
from typing import Protocol

from app import prometheus_client
from app.config import Settings
from app.event_correlation.dataset import DatasetContext
from app.event_correlation.errors import EventCorrelationError, InvalidRecordError
from app.event_correlation.models import MetricEvidence, MetricSample, SlingshotEvent, StageFailure
from app.event_correlation.query_generation import QueryGenerator
from app.event_correlation.rules import (
    ELEVATED_THRESHOLD, METRIC_NAME, is_elevated, metric_window, metric_window_comparison,
)
from app.event_correlation.search import source_diagnostic, strip_url_credentials
from app.event_correlation.timeutil import format_utc
from app.opensearch_catalog.redaction import RedactionPolicy

STAGE = "metric_query"
SUCCESS = "success"
EMPTY = "empty_result"
BASIS_SAMPLE = "sample_time"
SELECTOR_WINDOW = "5m2ms"
MAX_SERIES = 200
MAX_POINTS = 100_000


class MetricQueryError(EventCorrelationError):
    code = "invalid_metric_request"


class MetricPort(Protocol):
    endpoint: str
    redaction_policy: RedactionPolicy

    def query_instant(self, promql: str, instant: datetime) -> prometheus_client.ExecutionOutcome: ...


class PrometheusClientPort:
    def __init__(self, settings: Settings, trace=None):
        self._s = settings
        self._trace = trace
        self.endpoint = strip_url_credentials(settings.prometheus_url)
        self.redaction_policy = RedactionPolicy(mask_usernames=settings.opensearch_redact_usernames,
                                                ip_mode=settings.opensearch_redact_ip_mode)

    def query_instant(self, promql: str, instant: datetime) -> prometheus_client.ExecutionOutcome:
        if self._trace is None:
            return prometheus_client.query_instant(self._s.prometheus_url, promql, instant,
                                                   timeout=self._s.prometheus_timeout_seconds)

        def attempt(timeout):
            return prometheus_client.query_instant(self._s.prometheus_url, promql, instant, timeout=timeout)

        params = {"query": promql, "time": instant.timestamp()}
        outcome = self._trace.call(STAGE, "data_query", "/api/v1/query", params, attempt,
                                   self._s.prometheus_timeout_seconds)
        if outcome.status == "endpoint_unreachable":
            # A transient connection failure can be retried without changing sample coverage.
            outcome = self._trace.call(STAGE, "data_query", "/api/v1/query", params, attempt,
                                       self._s.prometheus_timeout_seconds, retry=True)
        return outcome


def escape_label_value(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MetricQueryError("the port (location) must be a non-empty string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise MetricQueryError("the port (location) contains a control character")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def build_promql(port: str) -> str:
    return f'{METRIC_NAME}{{location="{escape_label_value(port)}"}}[{SELECTOR_WINDOW}]'


@dataclass(frozen=True)
class GeneratedMetricQuery:
    promql: str
    start: datetime
    end: datetime
    instant: datetime
    dataset: DatasetContext
    executed: bool = False

    def as_dict(self) -> dict:
        return {"stage": STAGE, "data_source": "prometheus", "role": "source_samples",
                "metric": METRIC_NAME, "cluster": self.dataset.cluster,
                "purpose": "Retrieve individual stored samples for this port",
                "query": self.promql, "query_type": "instant", "time": format_utc(self.instant),
                "time_range": {"start": format_utc(self.start), "end": format_utc(self.end)},
                "executed": self.executed}


def _sample_window(dataset: DatasetContext, event: SlingshotEvent) -> tuple[datetime, datetime, datetime]:
    event.dataset.require_same(dataset, "event")
    # Round up to a storage tick. Two extra milliseconds keep the left-open selector below start.
    try:
        start, end = metric_window(event.event_timestamp)
        instant = end + timedelta(microseconds=(-end.microsecond) % 1000)
    except OverflowError as exc:
        raise MetricQueryError("the event time cannot be represented as a Prometheus sample window") from exc
    return start, end, instant


def build_metric_query(dataset: DatasetContext, event: SlingshotEvent) -> GeneratedMetricQuery:
    start, end, instant = _sample_window(dataset, event)
    return GeneratedMetricQuery(build_promql(event.port), start, end, instant, dataset)


_SAMPLE_SELECTOR = re.compile(
    r'\s*(?P<metric>[a-zA-Z_:][a-zA-Z0-9_:]*)\s*\{\s*location\s*=\s*'
    r'(?P<port>"(?:[^"\\\x00-\x1f]|\\["\\])*")\s*,?\s*\}\s*\[\s*'
    r'(?P<window>\w+)\s*\]\s*'
)


def sample_selector_location(query: object) -> str | None:
    """Return the port in a valid stored-sample selector."""
    match = _SAMPLE_SELECTOR.fullmatch(query) if isinstance(query, str) else None
    if match is None or match["metric"] != METRIC_NAME or match["window"] != SELECTOR_WINDOW:
        return None
    return json.loads(match["port"])


def _check_sample_selector(query: object, port: str) -> str | None:
    if sample_selector_location(query) != port:
        return "Use the catalog metric, one exact location matcher, and the supplied raw sample range."
    return None


@dataclass(frozen=True)
class MetricExecution:
    query: GeneratedMetricQuery
    status: str
    block: dict

    @property
    def ok(self) -> bool:
        return self.status in (SUCCESS, EMPTY)


@dataclass(frozen=True)
class MetricExclusion:
    labels: tuple[tuple[str, str], ...]
    reason: str
    timestamp: datetime | None = None
    value: float | None = None

    def as_dict(self) -> dict:
        return {"labels": dict(self.labels), "reason": self.reason,
                "timestamp": format_utc(self.timestamp) if self.timestamp is not None else None,
                "value": self.value, "timestamp_basis": BASIS_SAMPLE if self.timestamp else None}


@dataclass(frozen=True)
class MetricSeriesEvidence:
    labels: tuple[tuple[str, str], ...]
    evidence: tuple[MetricEvidence, ...]

    def as_dict(self) -> dict:
        return {"labels": dict(self.labels), "samples": [
            {**e.sample.as_dict(), "time_comparison": e.comparison.as_dict(),
             "timestamp_basis": BASIS_SAMPLE, "elevated": e.elevated}
            for e in self.evidence]}


@dataclass(frozen=True)
class MetricFetchResult:
    failure: StageFailure | None = None
    series: tuple[MetricSeriesEvidence, ...] = ()
    exclusions: tuple[MetricExclusion, ...] = ()
    execution: MetricExecution | None = None
    sampling: dict = field(default_factory=dict)
    points_considered: int = 0

    @property
    def ok(self) -> bool:
        return self.failure is None

    @property
    def evidence(self) -> tuple[MetricEvidence, ...]:
        return tuple(e for s in self.series for e in s.evidence)


def _sample_time(value) -> datetime:
    try:
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError
        return datetime.fromtimestamp(value, UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise InvalidRecordError("a metric point has no valid source timestamp") from exc


def _parse_matrix(data, dataset: DatasetContext) -> dict:
    if not isinstance(data, dict) or data.get("resultType") != "matrix":
        raise InvalidRecordError("expected a range-vector matrix with source timestamps")
    rows = data.get("result")
    if not isinstance(rows, list) or len(rows) > MAX_SERIES:
        raise InvalidRecordError("invalid result series array or series limit exceeded")
    series = {}
    count = 0
    for row in rows:
        labels = row.get("metric") if isinstance(row, dict) else None
        if (not isinstance(labels, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                     for k, v in labels.items())
                or not labels.get("location", "").strip()):
            raise InvalidRecordError("a metric series has invalid labels or no location")
        values = row.get("values")
        if not isinstance(values, list) or not values or "histograms" in row:
            raise InvalidRecordError("a metric series has unsupported or missing float samples")
        count += len(values)
        if count > MAX_POINTS:
            raise InvalidRecordError("source sample limit exceeded")
        key = tuple(sorted(labels.items()))
        points = series.setdefault(key, {})
        for pair in values:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise InvalidRecordError("a metric point is missing its timestamp or value")
            instant = _sample_time(pair[0])
            try:
                sample = MetricSample.build(dataset, labels.get("__name__", METRIC_NAME), labels, instant, pair[1])
            except OverflowError as exc:
                raise InvalidRecordError("a metric point has an invalid value") from exc
            previous = points.setdefault(instant, sample)
            if previous.value != sample.value:
                raise InvalidRecordError("one source series returned conflicting values at the same timestamp")
    return series


def fetch_metric(port: MetricPort, dataset: DatasetContext, event: SlingshotEvent, *,
                 generator: QueryGenerator | None = None) -> MetricFetchResult:
    try:
        if generator is None:
            query = build_metric_query(dataset, event)
        else:
            start, end, instant = _sample_window(dataset, event)
            promql = generator.generate(STAGE, {
                "metric": METRIC_NAME, "label": "location", "location": event.port,
                "selector_window": SELECTOR_WINDOW,
            }, lambda draft: _check_sample_selector(draft, event.port))
            query = GeneratedMetricQuery(promql, start, end, instant, dataset)
    except EventCorrelationError as exc:
        return MetricFetchResult(failure=StageFailure(STAGE, exc.code, str(exc)))

    def execution(status: str, metadata: dict | None = None) -> MetricExecution:
        block = {"execution_status": status, "result_type": "matrix", "resolved_time_range": query.as_dict()["time_range"],
                 "endpoint": port.endpoint, "fetched_at": format_utc(datetime.now(UTC))}
        if metadata is not None:
            block["metadata"] = metadata
        return MetricExecution(replace(query, executed=True), status, block)

    def fail(code: str, reason: str) -> MetricFetchResult:
        detail = source_diagnostic(reason, port.redaction_policy) or "Source samples could not be established."
        return MetricFetchResult(failure=StageFailure(STAGE, code, detail), execution=execution(code))

    try:
        outcome = port.query_instant(query.promql, query.instant)
    except Exception as exc:  # noqa: BLE001 - adapters are allowed to fail at the source boundary.
        return fail(getattr(exc, "code", "endpoint_error"), f"Source sample request failed: {exc}")
    if outcome.status not in (SUCCESS, EMPTY):
        code = outcome.status if outcome.status in ("timeout", "endpoint_unreachable") else "endpoint_error"
        return fail(code, outcome.error or "Source sample request failed.")
    if outcome.warnings or outcome.step_widened:
        return fail("endpoint_error", "Prometheus reported warnings or changed the query. Sample retrieval is incomplete.")
    try:
        parsed = _parse_matrix(outcome.raw_data, dataset)
        if bool(parsed) != (outcome.status == SUCCESS):
            raise InvalidRecordError("response status disagrees with the returned series")
    except InvalidRecordError as exc:
        return fail("endpoint_error", f"Source sample response is malformed: {exc}")

    series, excluded = [], []
    source_series = []
    considered = in_window = 0
    for key, points in sorted(parsed.items()):
        labels = dict(key)
        if labels["location"] != event.port or labels.get("__name__", METRIC_NAME) != METRIC_NAME:
            reason = "location_mismatch" if labels["location"] != event.port else "metric_name_mismatch"
            excluded.append(MetricExclusion(key, reason))
            continue
        kept, source_points = [], []
        for instant, sample in sorted(points.items()):
            considered += 1
            comparison = metric_window_comparison(instant, event.event_timestamp)
            if not comparison.satisfied:
                excluded.append(MetricExclusion(key, "outside_window", instant, sample.value))
                continue
            in_window += 1
            source_points.append({"timestamp": format_utc(instant), "value": sample.value})
            if is_elevated(sample.value):
                kept.append(MetricEvidence(sample, comparison, elevated=True))
        if source_points:
            source_series.append({"labels": labels, "points": source_points})
        if kept:
            series.append(MetricSeriesEvidence(key, tuple(kept)))
    presence = "present_in_window" if in_window else "no_samples_in_window"
    sampling = {"timestamp_basis": BASIS_SAMPLE, "method": "instant_range_vector",
                "selector_window": SELECTOR_WINDOW, "presence": presence, "samples_in_window": in_window,
                "elevated_threshold": ELEVATED_THRESHOLD}
    executed = execution(outcome.status, sampling)
    executed.block["series"] = source_series
    return MetricFetchResult(series=tuple(series), exclusions=tuple(excluded), sampling=sampling,
                             execution=executed, points_considered=considered)
