"""Job query skill (skill 4) and deterministic job overlap / deduplication.

The query asks OpenSearch for documents with `server_name` and `geoname` equal to the
mapped values whose interval can contain the event time. The query is only a
narrowing step: every returned document is re-checked in Python, which is the sole
authority on overlap (`start_time <= EventTimestamp < end_time`) and identity
(`(server_name, job_id)`).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.event_correlation.dataset import DatasetContext
from app.event_correlation.errors import EventCorrelationError, InvalidRecordError
from app.event_correlation.fields import PhysicalFields, fetch_physical_fields
from app.event_correlation.models import (
    JobEvidence, SlingshotEvent, SlurmJob, StageFailure, TimeComparison, TopologyMapping, TopologyResolution,
)
from app.event_correlation.query_generation import QueryGenerator
from app.event_correlation.registry import JOBS_PATTERN_ID, get_event_registry, require_pattern
from app.event_correlation.rules import half_open_comparison
from app.event_correlation.schema import SLURM_JOBS
from app.event_correlation.search import GeneratedQuery, SearchExecution, SearchPort, check_evidence_filters, run_search
from app.event_correlation.timeutil import format_utc
from app.opensearch_catalog.registry import IndexRegistry, PatternEntry

STAGE = "job_query"
DEFAULT_MAX_JOB_DOCUMENTS = 200
EXACT_FIELDS = ("server_name", "geoname")
DATE_FIELDS = ("start_time", "end_time")
OVERLAP_RULE = "start_time <= EventTimestamp < end_time"
_CONSISTENCY_FIELDS = ("start_time", "end_time", "job_state", "exit_code")


class JobQueryError(EventCorrelationError):
    code = "invalid_job_request"


def build_job_query(dataset: DatasetContext, mapping: TopologyMapping, event_time: datetime,
                    fields: PhysicalFields, entry: PatternEntry, *,
                    max_documents: int = DEFAULT_MAX_JOB_DOCUMENTS) -> GeneratedQuery:
    if mapping.cluster != dataset.cluster:
        from app.event_correlation.errors import DatasetScopeError
        raise DatasetScopeError(f"mapping is for cluster {mapping.cluster!r}, dataset is {dataset.cluster!r}")
    t = format_utc(event_time)
    body = {
        "track_total_hits": True,
        "size": max_documents,
        "_source": list(entry.output_projection),
        "sort": [{fields.date("start_time"): {"order": "asc"}}],
        "query": {"bool": {"filter": [
            {"term": {fields.exact("server_name"): mapping.slurm_server}},
            {"term": {fields.exact("geoname"): mapping.node_geoname}},
            {"range": {fields.date("start_time"): {"lte": t}}},
            {"range": {fields.date("end_time"): {"gt": t}}},
        ]}},
    }
    return GeneratedQuery(stage=STAGE, pattern_id=entry.pattern_id, index_pattern=entry.index_pattern, body=body,
                          dataset=dataset,
                          purpose=f"jobs on server {mapping.slurm_server!r} at location {mapping.node_geoname!r} "
                                  f"whose interval contains the event time ({OVERLAP_RULE})")


# ---- deterministic evaluation -------------------------------------------------------


@dataclass(frozen=True)
class JobExclusion:
    identity: tuple[str, str]
    geoname: str
    reason: str  # server_name_mismatch | geoname_mismatch | before_start | at_or_after_end
    comparison: TimeComparison
    source_id: str | None = None


@dataclass(frozen=True)
class JobEvaluation:
    jobs: tuple[JobEvidence, ...]
    exclusions: tuple[JobExclusion, ...]
    documents_considered: int


def _interval_reason(job: SlurmJob, event_time: datetime) -> str:
    return "before_start" if event_time < job.start_time else "at_or_after_end"


def deduplicate_jobs(pairs: list[tuple[SlurmJob, TimeComparison]], mapping: TopologyMapping) -> list[JobEvidence]:
    """Rule 5: one JobEvidence per `(server_name, job_id)` -- never `job_id` alone -- keeping every
    document as supporting evidence. Deterministic; disagreements between documents are reported."""
    groups: dict[tuple[str, str], list[tuple[SlurmJob, TimeComparison]]] = {}
    for job, cmp_ in pairs:
        groups.setdefault(job.identity, []).append((job, cmp_))
    evidence: list[JobEvidence] = []
    for identity in sorted(groups):
        group = sorted(groups[identity], key=lambda jc: (jc[0].start_time, jc[0].end_time, jc[0].source_id or ""))
        rep, cmp_ = group[0]
        docs = tuple(j for j, _ in group)
        inconsistent = tuple(f for f in _CONSISTENCY_FIELDS if len({getattr(d, f) for d in docs}) > 1)
        evidence.append(JobEvidence(
            job=rep, comparison=cmp_, duplicate_documents=len(docs), documents=docs,
            matched_geoname=rep.geoname, inconsistent_fields=inconsistent,
            slurm_node_listed=(mapping.slurm_node in rep.nodes_assigned) if rep.nodes_assigned else None))
    return evidence


def evaluate_jobs(documents: list[SlurmJob] | tuple[SlurmJob, ...], mapping: TopologyMapping,
                  event_time: datetime) -> JobEvaluation:
    """Apply Rules 3-5 to documents. Pure and deterministic; no source access."""
    matched: dict[tuple[str, str], list[tuple[SlurmJob, TimeComparison]]] = {}
    exclusions: list[JobExclusion] = []
    for job in sorted(documents, key=lambda j: (j.server_name, j.job_id, j.geoname, j.source_id or "")):
        cmp_ = half_open_comparison("job interval", OVERLAP_RULE, job.start_time, event_time, job.end_time)
        reason = None
        if job.server_name != mapping.slurm_server:
            reason = "server_name_mismatch"
        elif job.geoname != mapping.node_geoname:
            reason = "geoname_mismatch"
        elif not cmp_.satisfied:
            reason = _interval_reason(job, event_time)
        if reason:
            exclusions.append(JobExclusion(job.identity, job.geoname, reason, cmp_, job.source_id))
        else:
            matched.setdefault(job.identity, []).append((job, cmp_))

    flat = [pair for group in matched.values() for pair in group]
    evidence = deduplicate_jobs(flat, mapping)
    return JobEvaluation(jobs=tuple(evidence), exclusions=tuple(exclusions), documents_considered=len(documents))


# ---- fetch --------------------------------------------------------------------------


@dataclass(frozen=True)
class JobFetchResult:
    failure: StageFailure | None
    jobs: tuple[JobEvidence, ...] = ()
    exclusions: tuple[JobExclusion, ...] = ()
    execution: SearchExecution | None = None
    physical_fields: PhysicalFields | None = None
    documents_considered: int = 0

    @property
    def ok(self) -> bool:
        return self.failure is None


def fetch_jobs(port: SearchPort, dataset: DatasetContext, event: SlingshotEvent, resolution: TopologyResolution, *,
               registry: IndexRegistry | None = None,
               max_documents: int = DEFAULT_MAX_JOB_DOCUMENTS,
               generator: QueryGenerator | None = None) -> JobFetchResult:
    """Query and evaluate jobs for a resolved topology. Zero overlapping jobs is a successful result;
    a source failure, an incomplete response or an invalid document is a StageFailure."""
    event.dataset.require_same(dataset, "event")
    resolution.dataset.require_same(dataset, "topology resolution")

    def fail(code: str, message: str, **kw) -> JobFetchResult:
        return JobFetchResult(failure=StageFailure(STAGE, code, message), **kw)

    if not resolution.resolved or resolution.mapping is None:
        return fail("topology_not_resolved", "the job query needs a resolved topology mapping; none was available")
    mapping = resolution.mapping
    registry = registry or get_event_registry()
    entry = require_pattern(registry, JOBS_PATTERN_ID)
    try:
        fields = fetch_physical_fields(port, SLURM_JOBS, entry, exact=EXACT_FIELDS, dates=DATE_FIELDS)
        if generator is None:
            query = build_job_query(dataset, mapping, event.event_timestamp, fields, entry, max_documents=max_documents)
        else:
            values = {"server_name": mapping.slurm_server, "geoname": mapping.node_geoname}
            event_time = format_utc(event.event_timestamp)
            body = generator.generate(STAGE, {
                "index": entry.index_pattern, "fields": fields.as_dict(),
                "required_values": values, "event_time": event_time,
                "projection": entry.output_projection, "size": max_documents,
            }, lambda draft: check_evidence_filters(
                draft, entry, fields=fields, max_size=max_documents,
                terms={fields.exact(name): value for name, value in values.items()},
                ranges={fields.date("start_time"): {"lte": event_time}, fields.date("end_time"): {"gt": event_time}},
            ))
            query = GeneratedQuery(STAGE, entry.pattern_id, entry.index_pattern, body, dataset,
                                   "Find jobs active at the selected event time on the mapped node")
    except EventCorrelationError as exc:
        return fail(exc.code, str(exc))

    execution = run_search(port, entry, query, fields=fields,
                           resolved_time_range={"instant": format_utc(event.event_timestamp)})
    if not execution.ok:
        return fail(execution.status, execution.error or "the job query could not be run",
                    execution=execution, physical_fields=fields)
    if execution.truncated:
        return fail("incomplete_results",
                    f"the job results are incomplete: {len(execution.hits)} returned, source total "
                    f"{execution.total} ({execution.total_relation}); a partial job list was not used",
                    execution=execution, physical_fields=fields)
    docs: list[SlurmJob] = []
    for hit in execution.hits:
        try:
            docs.append(SlurmJob.from_source(hit.source, dataset, source_index=hit.index, source_id=hit.id))
        except InvalidRecordError as exc:
            return fail("invalid_source_record", f"document {hit.id!r} in the job results is invalid: {exc}",
                        execution=execution, physical_fields=fields)
    evaluation = evaluate_jobs(docs, mapping, event.event_timestamp)
    return JobFetchResult(failure=None, jobs=evaluation.jobs, exclusions=evaluation.exclusions,
                          execution=execution, physical_fields=fields,
                          documents_considered=evaluation.documents_considered)
