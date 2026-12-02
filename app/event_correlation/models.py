"""Typed models for the Slingshot event / Slurm job correlation workflow.

Field names are exactly those in the mentor document and are case-sensitive.
Each source model has a validating `from_source()` that requires the fields the
correlation rules depend on, parses timestamps strictly as UTC, and preserves
the dataset scope (supplied as metadata, never read from the record).

Nothing here queries a data source or evaluates a correlation rule.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Mapping

from app.event_correlation.dataset import DatasetContext
from app.event_correlation.errors import InvalidRecordError
from app.event_correlation.timeutil import format_utc, parse_utc

EDGE_PORT_TYPE = "edge"
LINK_DOWN_STATE = "LinkDown"


# ---- field helpers ----------------------------------------------------------------


def _require_str(doc: Mapping[str, Any], key: str, what: str) -> str:
    if key not in doc:
        raise InvalidRecordError(f"{what}: missing required field {key!r}")
    value = doc[key]
    if not isinstance(value, str) or not value.strip():
        raise InvalidRecordError(f"{what}: field {key!r} must be a non-empty string, got {value!r}")
    return value


def _optional_str(doc: Mapping[str, Any], key: str, what: str) -> str | None:
    value = doc.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidRecordError(f"{what}: field {key!r} must be a string, got {value!r}")
    return value


def _require_ts(doc: Mapping[str, Any], key: str, what: str) -> datetime:
    if key not in doc:
        raise InvalidRecordError(f"{what}: missing required field {key!r}")
    return parse_utc(doc[key], f"{what}.{key}")


def _optional_ts(doc: Mapping[str, Any], key: str, what: str) -> datetime | None:
    if doc.get(key) is None:
        return None
    return parse_utc(doc[key], f"{what}.{key}")


def _check_scope(dataset: DatasetContext, record_scope: DatasetContext | None, what: str) -> None:
    if record_scope is not None:
        dataset.require_same(record_scope, what)


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else format_utc(dt)


# ---- Slingshot port-state event ---------------------------------------------------


@dataclass(frozen=True)
class SlingshotEvent:
    """A `slingshot_portstate` document. `event_timestamp` (EventTimestamp) is the
    event time; `ingest_timestamp` (@timestamp) is preserved but never used as it."""
    dataset: DatasetContext
    switch: str
    port: str
    port_type: str
    neighbor: str
    port_state: str
    event_timestamp: datetime
    timestamp: datetime | None = None          # TimeStamp
    ingest_timestamp: datetime | None = None   # @timestamp
    source_index: str | None = None
    source_id: str | None = None

    @classmethod
    def from_source(cls, doc: Mapping[str, Any], dataset: DatasetContext, *,
                    source_index: str | None = None, source_id: str | None = None,
                    record_scope: DatasetContext | None = None) -> "SlingshotEvent":
        what = "slingshot_portstate record"
        if not isinstance(doc, Mapping):
            raise InvalidRecordError(f"{what}: expected an object, got {type(doc).__name__}")
        _check_scope(dataset, record_scope, what)
        return cls(
            dataset=dataset,
            switch=_require_str(doc, "Switch", what),
            port=_require_str(doc, "Port", what),
            port_type=_require_str(doc, "PortType", what),
            neighbor=_require_str(doc, "Neighbor", what),
            port_state=_require_str(doc, "PortState", what),
            event_timestamp=_require_ts(doc, "EventTimestamp", what),
            timestamp=_optional_ts(doc, "TimeStamp", what),
            ingest_timestamp=_optional_ts(doc, "@timestamp", what),
            source_index=source_index,
            source_id=source_id,
        )

    @property
    def is_edge_link_down(self) -> bool:
        return self.port_type == EDGE_PORT_TYPE and self.port_state == LINK_DOWN_STATE

    def as_dict(self) -> dict:
        return {
            "cluster": self.dataset.cluster, "Switch": self.switch, "Port": self.port,
            "PortType": self.port_type, "Neighbor": self.neighbor, "PortState": self.port_state,
            "EventTimestamp": format_utc(self.event_timestamp), "TimeStamp": _iso(self.timestamp),
            "@timestamp": _iso(self.ingest_timestamp),
            "source": {"index": self.source_index, "id": self.source_id},
        }


# ---- topology mapping -------------------------------------------------------------

TOPOLOGY_FIELDS = ("cluster", "neighbor", "node_geoname", "slurm_node", "slurm_server",
                   "valid_from", "valid_until")


@dataclass(frozen=True)
class TopologyMapping:
    """One row of the synthetic topology fixture."""
    cluster: str
    neighbor: str
    node_geoname: str
    slurm_node: str
    slurm_server: str
    valid_from: datetime
    valid_until: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, Any], index: int | None = None) -> "TopologyMapping":
        what = "topology fixture row" + ("" if index is None else f" #{index}")
        if not isinstance(row, Mapping):
            raise InvalidRecordError(f"{what}: expected an object, got {type(row).__name__}")
        unknown = sorted(set(row) - set(TOPOLOGY_FIELDS))
        if unknown:
            raise InvalidRecordError(f"{what}: unexpected field(s) {unknown}; allowed: {list(TOPOLOGY_FIELDS)}")
        valid_from = _require_ts(row, "valid_from", what)
        valid_until = _require_ts(row, "valid_until", what)
        if not valid_from < valid_until:
            raise InvalidRecordError(
                f"{what}: valid_from {format_utc(valid_from)} must be earlier than valid_until {format_utc(valid_until)}")
        return cls(
            cluster=_require_str(row, "cluster", what),
            neighbor=_require_str(row, "neighbor", what),
            node_geoname=_require_str(row, "node_geoname", what),
            slurm_node=_require_str(row, "slurm_node", what),
            slurm_server=_require_str(row, "slurm_server", what),
            valid_from=valid_from,
            valid_until=valid_until,
        )

    @property
    def target(self) -> tuple[str, str, str]:
        return (self.node_geoname, self.slurm_node, self.slurm_server)

    def as_dict(self) -> dict:
        return {
            "cluster": self.cluster, "neighbor": self.neighbor, "node_geoname": self.node_geoname,
            "slurm_node": self.slurm_node, "slurm_server": self.slurm_server,
            "valid_from": format_utc(self.valid_from), "valid_until": format_utc(self.valid_until),
        }


# ---- Slurm job --------------------------------------------------------------------


@dataclass(frozen=True)
class SlurmJob:
    """A `slurm_jobs-*` document (one per node location of a job)."""
    dataset: DatasetContext
    server_name: str
    job_id: str
    geoname: str
    start_time: datetime
    end_time: datetime
    job_name: str | None = None
    nodes_assigned: tuple[str, ...] = ()
    geolocation: str | None = None
    job_state: str | None = None
    exit_code: str | None = None
    ingest_timestamp: datetime | None = None  # @timestamp
    source_index: str | None = None
    source_id: str | None = None

    @classmethod
    def from_source(cls, doc: Mapping[str, Any], dataset: DatasetContext, *,
                    source_index: str | None = None, source_id: str | None = None,
                    record_scope: DatasetContext | None = None) -> "SlurmJob":
        what = "slurm_jobs record"
        if not isinstance(doc, Mapping):
            raise InvalidRecordError(f"{what}: expected an object, got {type(doc).__name__}")
        _check_scope(dataset, record_scope, what)
        nodes = doc.get("nodes_assigned")
        if nodes is None:
            nodes_t: tuple[str, ...] = ()
        elif isinstance(nodes, (list, tuple)) and all(isinstance(n, str) for n in nodes):
            nodes_t = tuple(nodes)
        else:
            raise InvalidRecordError(f"{what}: field 'nodes_assigned' must be a list of strings, got {nodes!r}")
        start = _require_ts(doc, "start_time", what)
        end = _require_ts(doc, "end_time", what)
        if end < start:
            raise InvalidRecordError(f"{what}: end_time {format_utc(end)} is before start_time {format_utc(start)}")
        return cls(
            dataset=dataset,
            server_name=_require_str(doc, "server_name", what),
            job_id=_require_str(doc, "job_id", what),
            geoname=_require_str(doc, "geoname", what),
            start_time=start, end_time=end,
            job_name=_optional_str(doc, "job_name", what),
            nodes_assigned=nodes_t,
            geolocation=_optional_str(doc, "geolocation", what),
            job_state=_optional_str(doc, "job_state", what),
            exit_code=_optional_str(doc, "exit_code", what),
            ingest_timestamp=_optional_ts(doc, "@timestamp", what),
            source_index=source_index, source_id=source_id,
        )

    @property
    def identity(self) -> tuple[str, str]:
        """Job identity for this synthetic dataset: `(server_name, job_id)`."""
        return (self.server_name, self.job_id)

    def as_dict(self) -> dict:
        return {
            "cluster": self.dataset.cluster, "server_name": self.server_name, "job_id": self.job_id,
            "job_name": self.job_name, "nodes_assigned": list(self.nodes_assigned),
            "geoname": self.geoname, "geolocation": self.geolocation,
            "start_time": format_utc(self.start_time), "end_time": format_utc(self.end_time),
            "job_state": self.job_state, "exit_code": self.exit_code,
            "@timestamp": _iso(self.ingest_timestamp),
            "source": {"index": self.source_index, "id": self.source_id},
        }


# ---- metric sample ----------------------------------------------------------------

_SAMPLE_CORE = ("metric", "timestamp", "value")


@dataclass(frozen=True)
class MetricSample:
    """One sample of a Prometheus-compatible series. `labels` keeps every label
    (including `location`, `switch`, `port` and any others) so series that differ
    only in other labels stay distinguishable."""
    dataset: DatasetContext
    metric: str
    labels: Mapping[str, str]
    timestamp: datetime
    value: float

    @classmethod
    def from_source(cls, doc: Mapping[str, Any], dataset: DatasetContext, *,
                    record_scope: DatasetContext | None = None) -> "MetricSample":
        """Build from the document's flat sample shape: `metric`, `timestamp`, `value`,
        plus every label as a top-level key (`location` is required)."""
        what = "metric sample"
        if not isinstance(doc, Mapping):
            raise InvalidRecordError(f"{what}: expected an object, got {type(doc).__name__}")
        _check_scope(dataset, record_scope, what)
        metric = _require_str(doc, "metric", what)
        _require_str(doc, "location", what)
        labels: dict[str, str] = {}
        for key, val in doc.items():
            if key in _SAMPLE_CORE:
                continue
            if not isinstance(val, str):
                raise InvalidRecordError(f"{what}: label {key!r} must be a string, got {val!r}")
            labels[key] = val
        return cls.build(dataset, metric, labels, doc.get("timestamp"), doc.get("value"))

    @classmethod
    def build(cls, dataset: DatasetContext, metric: str, labels: Mapping[str, str],
              timestamp: Any, value: Any) -> "MetricSample":
        what = "metric sample"
        if "location" not in labels or not isinstance(labels["location"], str) or not labels["location"].strip():
            raise InvalidRecordError(f"{what}: missing required label 'location'")
        if value is None or isinstance(value, bool):
            raise InvalidRecordError(f"{what}: value must be numeric, got {value!r}")
        try:
            number = float(value)  # Prometheus returns sample values as strings
        except (TypeError, ValueError) as exc:
            raise InvalidRecordError(f"{what}: value must be numeric, got {value!r}") from exc
        if not math.isfinite(number):
            raise InvalidRecordError(f"{what}: value must be finite, got {value!r}")
        return cls(dataset=dataset, metric=metric, labels=dict(labels),
                   timestamp=parse_utc(timestamp, f"{what}.timestamp"), value=number)

    @property
    def location(self) -> str:
        return self.labels["location"]

    def as_dict(self) -> dict:
        return {"cluster": self.dataset.cluster, "metric": self.metric, "labels": dict(self.labels),
                "timestamp": format_utc(self.timestamp), "value": self.value}


# ---- evidence / result ------------------------------------------------------------


@dataclass(frozen=True)
class TimeComparison:
    """A recorded time comparison, so a reviewer can see exactly what was compared."""
    subject: str
    rule: str
    instant: datetime
    lower: datetime | None
    upper: datetime | None
    lower_inclusive: bool
    upper_inclusive: bool
    satisfied: bool

    def as_dict(self) -> dict:
        return {"subject": self.subject, "rule": self.rule, "instant": format_utc(self.instant),
                "lower": _iso(self.lower), "upper": _iso(self.upper),
                "lower_inclusive": self.lower_inclusive, "upper_inclusive": self.upper_inclusive,
                "satisfied": self.satisfied}


class TopologyStatus(str, Enum):
    RESOLVED = "resolved"
    NO_MAPPING = "no_mapping"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class TopologyResolution:
    """Outcome of resolving an event's Neighbor through the time-valid fixture."""
    status: TopologyStatus
    dataset: DatasetContext
    neighbor: str
    event_time: datetime
    mapping: TopologyMapping | None
    valid_mappings: tuple[TopologyMapping, ...]
    comparisons: tuple[tuple[TopologyMapping, TimeComparison], ...]
    excluded_other_cluster: int
    message: str

    @property
    def resolved(self) -> bool:
        return self.status is TopologyStatus.RESOLVED

    def as_dict(self) -> dict:
        return {
            "status": self.status.value, "cluster": self.dataset.cluster, "neighbor": self.neighbor,
            "event_time": format_utc(self.event_time),
            "mapping": None if self.mapping is None else self.mapping.as_dict(),
            "valid_mappings": [m.as_dict() for m in self.valid_mappings],
            "comparisons": [{"mapping": m.as_dict(), "comparison": c.as_dict()} for m, c in self.comparisons],
            "excluded_other_cluster": self.excluded_other_cluster, "message": self.message,
        }


@dataclass(frozen=True)
class StageFailure:
    """A dependent stage could not be completed. Distinct from a valid empty result."""
    stage: str
    code: str
    message: str

    def as_dict(self) -> dict:
        return {"stage": self.stage, "code": self.code, "message": self.message}


@dataclass(frozen=True)
class JobEvidence:
    """One deduplicated job `(server_name, job_id)` that overlaps the event.

    `job` is the representative document; `documents` are every matching document
    (one per node location in the source) so the supporting evidence is kept."""
    job: SlurmJob
    comparison: TimeComparison
    duplicate_documents: int = 1
    documents: tuple[SlurmJob, ...] = ()
    matched_geoname: str | None = None
    inconsistent_fields: tuple[str, ...] = ()
    slurm_node_listed: bool | None = None  # informational: mapped slurm_node in nodes_assigned; not a matching rule

    def as_dict(self) -> dict:
        return {
            "identity": {"server_name": self.job.server_name, "job_id": self.job.job_id},
            "assessment": "potentially_affected",
            "job": self.job.as_dict(), "matched_geoname": self.matched_geoname,
            "time_comparison": self.comparison.as_dict(),
            "duplicate_documents": self.duplicate_documents,
            "source": [{"index": d.source_index, "id": d.source_id, "geoname": d.geoname} for d in self.documents],
            "inconsistent_fields": list(self.inconsistent_fields),
            "slurm_node_listed_in_nodes_assigned": self.slurm_node_listed,
        }


@dataclass(frozen=True)
class MetricEvidence:
    """An elevated metric observation, with the basis of its timestamp made explicit.

    basis "sample_time":     `sample.timestamp` IS the source sample's own timestamp (recovered with a
                             `timestamp()` companion query); `evaluation_times` are the query evaluation
                             instants at which Prometheus returned that sample (lookback can repeat it).
    basis "evaluation_time": the source sample time could NOT be recovered. `sample.timestamp` is the first
                             evaluation instant of a run of consecutive identical values and is NOT a claim
                             about when a raw sample occurred; `evaluation_times` lists the whole run."""
    sample: MetricSample
    comparison: TimeComparison
    elevated: bool
    basis: str = "sample_time"
    evaluation_times: tuple[datetime, ...] = ()


class CorrelationStatus(str, Enum):
    """Overall outcome of one correlation run. Only COMPLETED carries correlation findings."""
    COMPLETED = "completed"
    NO_EVENT = "no_event"
    NEEDS_CLARIFICATION = "needs_clarification"
    INCOMPLETE = "incomplete"
    TOPOLOGY_UNRESOLVED = "topology_unresolved"
    STAGE_FAILED = "stage_failed"


@dataclass(frozen=True)
class StageRecord:
    """What happened in one stage. `outcome` keeps an empty finding apart from a failure:
    completed | completed_empty | needs_clarification | incomplete | unresolved | failed | not_run.
    `executed` says whether a data source was actually called (None for a non-source stage)."""
    stage: str
    outcome: str
    detail: str = ""
    code: str | None = None
    executed: bool | None = None

    def as_dict(self) -> dict:
        return {"stage": self.stage, "outcome": self.outcome, "detail": self.detail, "code": self.code,
                "executed": self.executed}


@dataclass(frozen=True)
class CorrelationResult:
    """The final structured result of one correlation run (built by `correlate.correlate`).

    Findings (`jobs`, `metric_evidence`, `assessment`) are populated only for COMPLETED. If a required
    stage failed, or the event/topology could not be settled, they are empty and `failure` / `message`
    say why: partial findings are never presented."""
    status: str
    dataset: DatasetContext
    event: SlingshotEvent | None = None
    topology: TopologyResolution | None = None
    jobs: tuple[JobEvidence, ...] = ()
    metric_evidence: tuple[MetricEvidence, ...] = ()
    generated_queries: tuple[dict, ...] = ()
    assumptions: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    failed_stage: str | None = None
    message: str = ""
    # --- populated in Batch 5 (all optional, so Batch 1-3 constructions are unchanged) ---
    failure: StageFailure | None = None
    stages: tuple[StageRecord, ...] = ()
    selection: Any = None                       # event_query.EventSelection
    event_exclusions: tuple[tuple[str, str], ...] = ()   # (reason, source id) dropped by the event re-check
    job_exclusions: tuple[Any, ...] = ()        # job_query.JobExclusion
    metric_series: tuple[Any, ...] = ()         # metric_query.MetricSeriesEvidence (series never merged)
    metric_exclusions: tuple[Any, ...] = ()     # metric_query.MetricExclusion
    executions: tuple[dict, ...] = ()           # per-stage execution blocks (status, endpoint, interval, metadata)
    assessment_code: str | None = None
    assessment: str | None = None
    metric_basis: str | None = None             # "sample_time" | "evaluation_time" (None if the metric stage did not run)
    metric_sampling: Any = None                 # dict: step, scrape-interval/coverage status, recovery, observed spacing
