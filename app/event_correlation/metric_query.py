"""Metric query skill (skill 6): elevated port congestion around an event.

The workflow generates the document's PromQL,

    congestion_rxcongestion_cassini_blockedpercentage{location="<Port>"} > 75

and runs it through the EXISTING `app.prometheus_client.query_range` (no second HTTP
client) over `EventTimestamp - 5 minutes` through `EventTimestamp`. Every returned
point is then re-checked in Python with the rules in `rules.py`. The backend filter is a
narrowing step only; Python is the authority.

Source-sample time vs evaluation time (Checkpoint 3 correction)
---------------------------------------------------------------
`query_range` returns EVALUATION timestamps. Prometheus lookback (default 5 minutes) can
carry an older sample forward, so a sample taken at 18:09:00 is returned at the 18:10:00
evaluation point and would wrongly pass a 18:10-18:15 window if the evaluation time were
treated as the sample time. (Reproduced on Prometheus 2.53.2 and 3.5.0.)

The raw sample time IS recoverable inside the existing query contract: `timestamp(<selector>)`
returns the timestamp of the selected sample (not the evaluation time) when its argument is a
plain vector selector. It cannot be applied to the filtered expression (`timestamp(<selector> > 75)`
returns the evaluation time), so a COMPANION query over the same range and step,

    timestamp(congestion_rxcongestion_cassini_blockedpercentage{location="<Port>"})

supplies the raw timestamp for every evaluation point. The two responses are joined on the full
label set (minus `__name__`, which `timestamp()` drops) and the evaluation time. The value
threshold and the window are then applied in Python to the RAW sample, one evidence record per
distinct source sample (lookback repeats are folded into `evaluation_times`).

If the raw time cannot be recovered (the backend rejects `timestamp()`, the companion fails, its
step was widened, or the two responses do not join consistently) the result is labelled
`evaluation_time`: evidence is reported as "an elevated value was returned at evaluation time T",
never as "a raw sample occurred inside the window".

Evaluation-step resolution
--------------------------
A step that divides the 5-minute window evaluates both bounds but does not guarantee that every
sample between them is seen: a sample that is replaced by a newer one before the next evaluation
point is never returned (reproduced: a one-sample spike at 18:12:15 on a 15 s scrape is missed at a
30 s or 60 s step and found at 15 s). Complete coverage needs `step <= scrape interval`.

The existing Prometheus client can only issue query calls, so the scrape interval cannot be read from
the backend through it (a real Prometheus publishes it at `/api/v1/status/config` and
`/api/v1/targets`, and the simulator is not available). Therefore:
  * the default step is the finest practical one, 1 s (at most 301 points per series; no scrape
    interval is guessed);
  * a caller that knows the scrape interval passes `scrape_interval_seconds`; a coarser step is then
    rejected, and coverage is reported as confirmed;
  * otherwise coverage is `scrape_interval_unknown` and negative findings are worded as "none found at
    the evaluated points", never as "every sample was checked". The spacing between the raw samples
    actually observed is reported as evidence, not as a verified scrape interval.

If the client widened the step (`step_widened`) the grid no longer contains the window bounds, so the
stage FAILS (`step_widened`). Cluster scope is dataset metadata; no `cluster` label is added to either
query. Never raises for source problems: they are returned as a `StageFailure`. A successful empty
response is a valid result, not a failure.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from app import prometheus_client
from app.config import Settings
from app.event_correlation.dataset import DatasetContext
from app.event_correlation.errors import EventCorrelationError, InvalidRecordError
from app.event_correlation.models import MetricEvidence, MetricSample, SlingshotEvent, StageFailure
from app.event_correlation.rules import (
    ELEVATED_THRESHOLD, METRIC_NAME, METRIC_WINDOW, in_metric_window, is_elevated, metric_window,
    metric_window_comparison,
)
from app.event_correlation.timeutil import format_utc
from app.opensearch_catalog.redaction import RedactionPolicy, safe_diagnostic

STAGE = "metric_query"
COMPANION_STAGE = "metric_timestamp_query"
DEFAULT_STEP_SECONDS = 1
MAX_SERIES = 200            # more series than this at one port is not a sensible result; fail, don't truncate
MAX_POINTS_PER_SERIES = 1000

SUCCESS = "success"
EMPTY = "empty_result"
OK_STATUSES = frozenset({SUCCESS, EMPTY})

BASIS_SAMPLE = "sample_time"
BASIS_EVALUATION = "evaluation_time"

COVERAGE_CONFIRMED = "step_not_coarser_than_scrape_interval"
COVERAGE_UNKNOWN = "scrape_interval_unknown"
COVERAGE_DOUBTFUL = "samples_may_be_skipped"

TIMESTAMP_SEMANTICS_NOTE = (
    "query_range returns evaluation timestamps, and Prometheus may carry an older sample forward (default "
    "lookback 5 minutes) to a later evaluation time. The raw sample time is recovered with a companion "
    "timestamp() query; if that is unavailable, evidence is labelled evaluation-time only and is not "
    "claimed to be a sample inside the window.")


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


def _selector(port: str) -> str:
    return f'{METRIC_NAME}{{location="{escape_label_value(port)}"}}'


def build_promql(port: str) -> str:
    """The document's expression, with `location` equal to the COMPLETE event Port."""
    return f"{_selector(port)} > {ELEVATED_THRESHOLD}"


def build_timestamp_promql(port: str) -> str:
    """The companion expression: the same plain selector wrapped in `timestamp()`. It deliberately has no
    `> 75`: `timestamp()` returns the raw sample time only for a plain vector selector."""
    return f"timestamp({_selector(port)})"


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
    role: str = "primary"   # primary | timestamp_companion

    def as_dict(self) -> dict:
        return {"stage": self.stage, "data_source": "prometheus", "role": self.role, "metric": METRIC_NAME,
                "cluster": self.dataset.cluster, "purpose": self.purpose, "query": self.promql,
                "query_type": "range",
                "time_range": {"start": format_utc(self.start), "end": format_utc(self.end),
                               "step_seconds": self.step_seconds},
                "executed": self.executed}


def build_metric_query(dataset: DatasetContext, event: SlingshotEvent, *,
                       step_seconds: int = DEFAULT_STEP_SECONDS,
                       scrape_interval_seconds: int | None = None) -> GeneratedMetricQuery:
    event.dataset.require_same(dataset, "event")
    if isinstance(step_seconds, bool) or not isinstance(step_seconds, int) or step_seconds <= 0:
        raise MetricQueryError("step_seconds must be a positive integer")
    window_seconds = int(METRIC_WINDOW.total_seconds())
    if window_seconds % step_seconds:
        raise MetricQueryError(
            f"step_seconds={step_seconds} does not divide the {window_seconds}s window, so the upper bound "
            "(the event time) would not be an evaluation point")
    if scrape_interval_seconds is not None:
        if (isinstance(scrape_interval_seconds, bool) or not isinstance(scrape_interval_seconds, int)
                or scrape_interval_seconds <= 0):
            raise MetricQueryError("scrape_interval_seconds must be a positive integer when given")
        if step_seconds > scrape_interval_seconds:
            raise MetricQueryError(
                f"step_seconds={step_seconds} is coarser than the {scrape_interval_seconds}s scrape interval, so "
                "samples between evaluation points could be skipped; no query was generated",
                code="step_coarser_than_scrape_interval")
    start, end = metric_window(event.event_timestamp)
    return GeneratedMetricQuery(
        stage=STAGE, promql=build_promql(event.port), port=event.port, start=start, end=end,
        step_seconds=step_seconds, dataset=dataset,
        purpose=f"elevated (> {ELEVATED_THRESHOLD}) {METRIC_NAME} on location {event.port!r} from "
                f"EventTimestamp - 5 minutes through EventTimestamp (both inclusive)")


def build_timestamp_query(primary: GeneratedMetricQuery) -> GeneratedMetricQuery:
    """The companion over the identical range and step, so its evaluation points join the primary's."""
    return replace(primary, stage=COMPANION_STAGE, promql=build_timestamp_promql(primary.port),
                   role="timestamp_companion", executed=False,
                   purpose=f"source-sample timestamps of {METRIC_NAME} on location {primary.port!r} at the same "
                           "evaluation points (timestamp() of the plain selector; no threshold applied)")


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
    """A returned point, sample or series the Python re-check did not accept as evidence."""
    labels: tuple[tuple[str, str], ...]
    reason: str  # outside_window | not_elevated | location_mismatch | metric_name_mismatch
    timestamp: datetime | None = None
    value: float | None = None
    basis: str | None = None                  # what `timestamp` is: sample_time | evaluation_time
    evaluation_times: tuple[datetime, ...] = ()

    def as_dict(self) -> dict:
        return {"labels": dict(self.labels), "reason": self.reason,
                "timestamp": None if self.timestamp is None else format_utc(self.timestamp), "value": self.value,
                "timestamp_basis": self.basis, "evaluation_times": [format_utc(t) for t in self.evaluation_times]}


@dataclass(frozen=True)
class MetricSeriesEvidence:
    """One returned series with its full label set. Series are never merged."""
    labels: tuple[tuple[str, str], ...]
    evidence: tuple[MetricEvidence, ...]

    def as_dict(self) -> dict:
        return {"labels": dict(self.labels),
                "samples": [{"timestamp": format_utc(e.sample.timestamp), "value": e.sample.value,
                             "elevated": e.elevated, "timestamp_basis": e.basis,
                             "evaluation_times": [format_utc(t) for t in e.evaluation_times],
                             "time_comparison": e.comparison.as_dict()}
                            for e in self.evidence]}


@dataclass(frozen=True)
class MetricFetchResult:
    failure: StageFailure | None
    series: tuple[MetricSeriesEvidence, ...] = ()
    exclusions: tuple[MetricExclusion, ...] = ()
    execution: MetricExecution | None = None
    points_considered: int = 0
    companion: MetricExecution | None = None   # the timestamp() query (None if it was never run)
    basis: str = BASIS_SAMPLE                  # basis of every item in `series`
    sampling: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.failure is None

    @property
    def evidence(self) -> tuple[MetricEvidence, ...]:
        return tuple(e for s in self.series for e in s.evidence)

    @property
    def coverage_confirmed(self) -> bool:
        return self.sampling.get("coverage") == COVERAGE_CONFIRMED


# ---- response validation ------------------------------------------------------------

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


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


# ---- raw sample time recovery -------------------------------------------------------


class _RecoveryError(Exception):
    """The companion response could not be joined to the primary one consistently."""


Key = tuple[tuple[str, str], ...]


def _joined_key(labels: dict[str, str]) -> Key:
    """The join key: every label except `__name__` (which `timestamp()` drops)."""
    return tuple(sorted((k, v) for k, v in labels.items() if k != "__name__"))


def _raw_time(seconds: float) -> datetime:
    """Prometheus renders the sample time as epoch seconds with millisecond precision."""
    return _EPOCH + timedelta(milliseconds=round(seconds * 1000))


def _raw_map(parsed: list[tuple[dict[str, str], list[MetricSample]]]) -> dict[Key, dict[datetime, datetime]]:
    """evaluation time -> raw sample time, per series. A raw time after its evaluation time is impossible
    (a sample cannot be selected before it exists), so such a response is rejected."""
    out: dict[Key, dict[datetime, datetime]] = {}
    for labels, samples in parsed:
        points: dict[datetime, datetime] = {}
        for s in samples:
            raw = _raw_time(s.value)
            if raw > s.timestamp:
                raise _RecoveryError(f"a raw sample time ({format_utc(raw)}) is after its evaluation time "
                                     f"({format_utc(s.timestamp)})")
            points[s.timestamp] = raw
        out[_joined_key(labels)] = points
    return out


def observed_spacing(raw: dict[Key, dict[datetime, datetime]]) -> dict | None:
    """Spacing between the DISTINCT raw samples actually observed. Evidence about the sampling, not a
    verified scrape interval."""
    gaps: list[float] = []
    samples = 0
    for points in raw.values():
        times = sorted(set(points.values()))
        samples += len(times)
        gaps += [(b - a).total_seconds() for a, b in zip(times, times[1:])]
    if not raw:
        return None
    return {"series": len(raw), "distinct_samples": samples,
            "min_gap_seconds": round(min(gaps), 3) if gaps else None,
            "max_gap_seconds": round(max(gaps), 3) if gaps else None}


# ---- evaluation ---------------------------------------------------------------------

EVAL_SUBJECT = "metric evaluation timestamp"
EVAL_RULE = "EventTimestamp - 5 minutes <= evaluation_timestamp <= EventTimestamp"
SAMPLE_SUBJECT = "source sample timestamp"
SAMPLE_RULE = "EventTimestamp - 5 minutes <= source_sample_timestamp <= EventTimestamp"


def _series_prechecks(labels: dict[str, str], port: str) -> str | None:
    if labels["location"] != port:
        return "location_mismatch"
    if labels.get("__name__", METRIC_NAME) != METRIC_NAME:
        return "metric_name_mismatch"
    return None


def evaluate_with_sample_times(parsed: list[tuple[dict[str, str], list[MetricSample]]],
                               raw: dict[Key, dict[datetime, datetime]], port: str, event_time: datetime,
                               dataset: DatasetContext,
                               ) -> tuple[tuple[MetricSeriesEvidence, ...], tuple[MetricExclusion, ...], int]:
    """Apply the document's rules to the RAW source samples. Pure; no source access.

    Points that Prometheus returned only because of lookback carry-forward are folded into the one raw
    sample they come from; the sample is evidence only if ITS OWN timestamp is inside the inclusive window
    and ITS value is strictly > 75. Raises `_RecoveryError` if the companion data does not join."""
    series_out: list[MetricSeriesEvidence] = []
    exclusions: list[MetricExclusion] = []
    considered = 0
    for labels, samples in sorted(parsed, key=lambda p: tuple(sorted(p[0].items()))):
        key = tuple(sorted(labels.items()))
        considered += len(samples)
        reason = _series_prechecks(labels, port)
        if reason:
            exclusions.append(MetricExclusion(key, reason))
            continue
        by_sample: dict[datetime, list[MetricSample]] = {}
        for s in samples:
            if not in_metric_window(s.timestamp, event_time):   # an evaluation point outside the queried range
                exclusions.append(MetricExclusion(key, "outside_window", s.timestamp, s.value, BASIS_EVALUATION))
                continue
            sample_time = raw.get(_joined_key(labels), {}).get(s.timestamp)
            if sample_time is None:
                raise _RecoveryError(f"no source sample time was returned for series {dict(key)!r} at evaluation "
                                     f"time {format_utc(s.timestamp)}")
            by_sample.setdefault(sample_time, []).append(s)
        kept: list[MetricEvidence] = []
        for sample_time in sorted(by_sample):
            points = by_sample[sample_time]
            if len({p.value for p in points}) > 1:
                raise _RecoveryError(f"one source sample ({format_utc(sample_time)}) was returned with different "
                                     "values")
            value, evals = points[0].value, tuple(sorted(p.timestamp for p in points))
            cmp_ = metric_window_comparison(sample_time, event_time, subject=SAMPLE_SUBJECT, rule=SAMPLE_RULE)
            if not cmp_.satisfied:
                exclusions.append(MetricExclusion(key, "outside_window", sample_time, value, BASIS_SAMPLE, evals))
            elif not is_elevated(value):
                exclusions.append(MetricExclusion(key, "not_elevated", sample_time, value, BASIS_SAMPLE, evals))
            else:
                kept.append(MetricEvidence(
                    sample=MetricSample.build(dataset, labels.get("__name__", METRIC_NAME), labels, sample_time, value),
                    comparison=cmp_, elevated=True, basis=BASIS_SAMPLE, evaluation_times=evals))
        if kept:
            series_out.append(MetricSeriesEvidence(labels=key, evidence=tuple(kept)))
    return tuple(series_out), tuple(exclusions), considered


def evaluate_series(parsed: list[tuple[dict[str, str], list[MetricSample]]], port: str, event_time: datetime,
                    step_seconds: int = DEFAULT_STEP_SECONDS,
                    ) -> tuple[tuple[MetricSeriesEvidence, ...], tuple[MetricExclusion, ...], int]:
    """The FALLBACK evaluation, used only when raw sample times could not be recovered. Pure.

    A point is kept if its EVALUATION time is inside the inclusive window and its value is strictly > 75.
    That says nothing about when the underlying raw sample occurred, so the evidence is labelled
    `evaluation_time`. Consecutive evaluation points (exactly one step apart) with the same value are one
    run, because lookback repeats a single sample across many evaluation points."""
    series_out: list[MetricSeriesEvidence] = []
    exclusions: list[MetricExclusion] = []
    considered = 0
    step = timedelta(seconds=step_seconds)
    for labels, samples in sorted(parsed, key=lambda p: tuple(sorted(p[0].items()))):
        key = tuple(sorted(labels.items()))
        considered += len(samples)
        reason = _series_prechecks(labels, port)
        if reason:
            exclusions.append(MetricExclusion(key, reason))
            continue
        kept: list[MetricSample] = []
        for s in sorted(samples, key=lambda s: s.timestamp):
            if not in_metric_window(s.timestamp, event_time):
                exclusions.append(MetricExclusion(key, "outside_window", s.timestamp, s.value, BASIS_EVALUATION))
            elif not is_elevated(s.value):
                exclusions.append(MetricExclusion(key, "not_elevated", s.timestamp, s.value, BASIS_EVALUATION))
            else:
                kept.append(s)
        runs: list[list[MetricSample]] = []
        for s in kept:
            if runs and s.value == runs[-1][-1].value and s.timestamp - runs[-1][-1].timestamp == step:
                runs[-1].append(s)
            else:
                runs.append([s])
        evidence = tuple(MetricEvidence(
            sample=run[0],
            comparison=metric_window_comparison(run[0].timestamp, event_time, subject=EVAL_SUBJECT, rule=EVAL_RULE),
            elevated=True, basis=BASIS_EVALUATION, evaluation_times=tuple(p.timestamp for p in run)) for run in runs)
        if evidence:
            series_out.append(MetricSeriesEvidence(labels=key, evidence=evidence))
    return tuple(series_out), tuple(exclusions), considered


# ---- execution ----------------------------------------------------------------------


def _now() -> str:
    return format_utc(datetime.now(timezone.utc))


def _execute(port: MetricPort, query: GeneratedMetricQuery, dataset: DatasetContext,
             ) -> tuple[MetricExecution, list | None, StageFailure | None]:
    """Call the port once and validate the response. Returns (execution, parsed matrix | None, failure | None)."""
    policy = port.redaction_policy
    resolved = {"start": format_utc(query.start), "end": format_utc(query.end), "step_seconds": query.step_seconds}

    def block(status: str, error: str | None = None, extra: dict | None = None) -> dict:
        out = {"execution_status": status, "resolved_time_range": resolved, "endpoint": port.endpoint,
               "fetched_at": _now(), "result_type": "matrix", "role": query.role}
        if error is not None:
            out["error"] = error
        if extra:
            out["metadata"] = extra
        return out

    executed = replace(query, executed=True)  # from here the port is called

    def failed(code: str, msg: str, widened: bool = False) -> tuple[MetricExecution, None, StageFailure]:
        return (MetricExecution(executed, code, msg, widened, block(code, msg)), None,
                StageFailure(query.stage, code, msg))

    try:
        outcome = port.query_range(query.promql, query.start, query.end, query.step_seconds)
    except Exception as exc:  # noqa: BLE001 -- the client can raise on a non-object JSON body; that is a source failure
        return failed("endpoint_error", safe_diagnostic(f"metric query call failed: {exc}", policy) or "")
    widened = bool(outcome.step_widened)
    status = outcome.status
    if status not in OK_STATUSES:
        code = status if status in ("endpoint_unreachable", "endpoint_error", "timeout") else "endpoint_error"
        return failed(code, safe_diagnostic(outcome.error or f"unrecognised execution status {status!r}", policy) or "",
                      widened)
    try:
        parsed = _parse_matrix(outcome.raw_data, dataset)
    except InvalidRecordError as exc:
        return failed("endpoint_error", safe_diagnostic(f"The metric response was malformed: {exc}", policy) or "",
                      widened)
    if status == EMPTY and parsed:
        return failed("endpoint_error", "The metric response was malformed: reported empty but contains series", widened)
    if status == SUCCESS and not parsed:
        return failed("endpoint_error", "The metric response was malformed: reported success but contains no series",
                      widened)
    # The final status/metadata are filled in by the caller once the evidence is evaluated.
    return MetricExecution(executed, status, None, widened, block(status)), parsed, None


def fetch_metric(port: MetricPort, dataset: DatasetContext, event: SlingshotEvent, *,
                 step_seconds: int = DEFAULT_STEP_SECONDS,
                 scrape_interval_seconds: int | None = None) -> MetricFetchResult:
    """Generate, execute and evaluate the metric queries for one event. Zero elevated samples is a
    successful result; a source failure or a malformed response of the PRIMARY query is a StageFailure.
    A failed or unusable COMPANION query is not: it downgrades the evidence to `evaluation_time` and says why."""
    def fail(code: str, message: str, execution: MetricExecution | None = None,
             companion: MetricExecution | None = None) -> MetricFetchResult:
        return MetricFetchResult(failure=StageFailure(STAGE, code, message), execution=execution, companion=companion)

    try:
        query = build_metric_query(dataset, event, step_seconds=step_seconds,
                                   scrape_interval_seconds=scrape_interval_seconds)
    except EventCorrelationError as exc:
        return fail(exc.code, str(exc))

    ex, parsed, failure = _execute(port, query, dataset)
    if failure:
        return fail(failure.code, failure.message, ex)
    if ex.step_widened:
        ex = replace(ex, block={**ex.block, "metadata": {"step_seconds_requested": step_seconds, "step_widened": True}})
        return fail("step_widened",
                    "the Prometheus client widened the query step, so the window bounds are no longer "
                    "evaluation points and samples may have been skipped; the metric evidence is not reliable", ex)

    # -- companion: raw sample times --------------------------------------------------
    companion_q = build_timestamp_query(query)
    cex, cparsed, cfailure = _execute(port, companion_q, dataset)
    raw: dict[Key, dict[datetime, datetime]] | None = None
    recovery_reason: str | None = None
    if cfailure:
        recovery_reason = f"the timestamp() companion query failed ({cfailure.code}): {cfailure.message}"
    elif cex.step_widened:
        recovery_reason = "the timestamp() companion query's step was widened, so its points do not join the primary's"
    else:
        try:
            raw = _raw_map(cparsed or [])
        except _RecoveryError as exc:
            recovery_reason = str(exc)

    series: tuple[MetricSeriesEvidence, ...]
    basis = BASIS_SAMPLE
    if raw is not None:
        try:
            series, exclusions, considered = evaluate_with_sample_times(parsed, raw, event.port,
                                                                         event.event_timestamp, dataset)
        except _RecoveryError as exc:
            raw, recovery_reason = None, str(exc)
    if raw is None:
        basis = BASIS_EVALUATION
        series, exclusions, considered = evaluate_series(parsed, event.port, event.event_timestamp, step_seconds)

    spacing = observed_spacing(raw) if raw is not None else None
    if spacing and spacing["min_gap_seconds"] is not None and spacing["min_gap_seconds"] < step_seconds:
        coverage = COVERAGE_DOUBTFUL
    elif scrape_interval_seconds is not None:
        coverage = COVERAGE_CONFIRMED
    else:
        coverage = COVERAGE_UNKNOWN
    sampling = {
        "step_seconds": step_seconds, "scrape_interval_seconds": scrape_interval_seconds, "coverage": coverage,
        "timestamp_basis": basis,
        "recovery": {"status": "recovered" if raw is not None else "unavailable", "reason": recovery_reason},
        "observed_sample_spacing": spacing,
    }
    meta = {"step_seconds_requested": step_seconds, "step_widened": False, "timestamp_basis": basis,
            "series_returned": len(parsed), "points_returned": considered,
            "series_with_evidence": len(series), "evidence_points": sum(len(s.evidence) for s in series),
            "excluded_points": len(exclusions), "coverage": coverage,
            "timestamp_recovery": sampling["recovery"]["status"]}
    final_status = SUCCESS if series else EMPTY
    execution = replace(ex, status=final_status, block={**ex.block, "execution_status": final_status, "metadata": meta})
    return MetricFetchResult(failure=None, series=series, exclusions=exclusions, execution=execution,
                             points_considered=considered, companion=cex, basis=basis, sampling=sampling)
