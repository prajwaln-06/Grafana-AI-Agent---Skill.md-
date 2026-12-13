"""Event-level orchestration and deterministic evaluation of source evidence.

    select event -> resolve topology -> fetch jobs -> fetch metric -> assess

Each stage is the existing, separately tested function (`fetch_events` / `select_event`,
`TopologyFixture.resolve`, `fetch_jobs`, `fetch_metric`); this module only sequences them,
records what happened, and combines their evidence. It adds NO rule of its own: overlap,
deduplication, window and threshold decisions stay in `rules.py`, `job_query.py` and
`metric_query.py`. Source stages accept independently validated Generator drafts.

Outcomes (`CorrelationStatus`):
  COMPLETED            every stage ran; findings are populated (they may legitimately be empty)
  NO_EVENT             a completed, valid "no matching LinkDown event" result
  NEEDS_CLARIFICATION  several events (or one event with truncated results); nothing is picked
  INCOMPLETE           event results were truncated with no usable candidate; absence is not concluded
  TOPOLOGY_UNRESOLVED  no valid mapping, or an ambiguous one; no mapping is assumed, later stages do not run
  STAGE_FAILED         a source failed, was incomplete or malformed; findings from stages that did
                       complete are WITHHELD, never presented as a partial correlation

The selected event anchors every plan. Workload evidence requires topology. Same-port
metric evidence can run from the event alone.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.event_correlation import metric_query as mq
from app.event_correlation.errors import EventCorrelationError
from app.event_correlation.execution import ExecutionTrace
from app.event_correlation.event_query import EventRequest, EventSelectionStatus, fetch_events, select_event
from app.event_correlation.job_query import DEFAULT_MAX_JOB_DOCUMENTS, JobFetchResult, fetch_jobs
from app.event_correlation.models import (
    CorrelationResult, CorrelationStatus, JobEvidence, MetricEvidence, SlingshotEvent, StageFailure, StageRecord,
    TopologyResolution, TopologyStatus,
)
from app.event_correlation.query_generation import QueryGenerator
from app.event_correlation.rules import ELEVATED_THRESHOLD
from app.event_correlation.search import SearchPort
from app.event_correlation.timeutil import format_utc
from app.event_correlation.topology import TopologyFixture
from app.opensearch_catalog.registry import IndexRegistry, RegistryError

EVENT_STAGE = "event_query"
TOPOLOGY_STAGE = "topology_lookup"
JOB_STAGE = "job_query"
METRIC_STAGE = "metric_query"
STAGES = (EVENT_STAGE, TOPOLOGY_STAGE, JOB_STAGE, METRIC_STAGE)
SOURCE_STAGES = frozenset((EVENT_STAGE, JOB_STAGE, METRIC_STAGE))

# ---- fixed wording (the document's limitations, stated once) -------------------------

AFFECTED_LABEL = "Potentially affected"
ASSESSMENT_AFFECTED = "Potentially affected; performance impact is not established."
LIMIT_POTENTIAL = ("A matching job is potentially affected, not proven failed or slowed: the link event "
                   "alone does not show job failure, performance degradation or root cause.")
LIMIT_LINKDOWN = "A LinkDown event alone does not prove performance degradation."
LIMIT_CONGESTION = ("Elevated congestion evidence is additional evidence only; it does not establish causation "
                    "or performance degradation.")
LIMIT_SUCCESS = ("A successful job outcome (for example COMPLETED with exit code 0:0) does not imply that no "
                 "slowdown occurred.")
LIMIT_BACKEND_SCOPE = ("Dataset scope comes from deployment-owned source assertions. "
                       "The backends do not independently report that scope.")
LIMIT_METRIC_MEANING = ("The threshold and window are investigation rules applied to the stored source samples. "
                        "Metric units and aggregation semantics depend on the deployment.")

ASSUMPTIONS = (
    "Cluster scope is configured for each data source using deployment metadata.",
    "Event time is EventTimestamp, not @timestamp. Only edge-port LinkDown records are considered (case-sensitive).",
    "The configured topology mapping supplies the explicit Neighbor-to-node relationship and applies when "
    "valid_from <= EventTimestamp < valid_until.",
    "A job overlaps the event if start_time <= EventTimestamp < end_time, matched on the mapped server_name and "
    "geoname. Job identity is (server_name, job_id). The documents of one job are kept.",
    f"A metric sample is elevated if its value is strictly greater than {ELEVATED_THRESHOLD} (exercise threshold). "
    "It is associated with the event if its location equals the event's complete Port and its timestamp is within "
    "five minutes before, or at, the event (both bounds inclusive). The metric's switch label is not equated with "
    "the event's Switch.",
    "Prometheus returns stored source samples in a range vector. The five-minute bounds and strict "
    "threshold are applied locally to those samples.",
)

ASSESSMENT_CODES = {
    (True, True): "potentially_affected_with_elevated_congestion",
    (True, False): "potentially_affected_no_elevated_congestion",
    (False, True): "no_overlapping_job_elevated_congestion",
    (False, False): "no_overlapping_job_no_elevated_congestion",
}
def assess(jobs: tuple[JobEvidence, ...] | list[JobEvidence],
           metric_evidence: tuple[MetricEvidence, ...] | list[MetricEvidence], *,
           presence: str = "present_in_window") -> tuple[str, str]:
    """Explain the evidence without assigning job impact or causation."""
    code = ASSESSMENT_CODES[(bool(jobs), bool(metric_evidence))]
    if metric_evidence:
        telemetry = f"Elevated source samples (> {ELEVATED_THRESHOLD}) were found on the same port in the window."
    elif presence == "present_in_window":
        telemetry = f"No source sample in the window exceeded {ELEVATED_THRESHOLD}."
    else:
        code = "potentially_affected_congestion_unknown" if jobs else "no_overlapping_job_congestion_unknown"
        telemetry = "No source samples were returned for this port in the window. Congestion is unknown."
    if jobs and metric_evidence:
        return code, ASSESSMENT_AFFECTED
    headline = ASSESSMENT_AFFECTED if jobs else "No overlapping Slurm job was found for the mapped node."
    return code, f"{headline} {telemetry}"


def _limitations(jobs: tuple[JobEvidence, ...]) -> tuple[str, ...]:
    out = [LIMIT_POTENTIAL, LIMIT_LINKDOWN, LIMIT_CONGESTION, LIMIT_SUCCESS, LIMIT_BACKEND_SCOPE, LIMIT_METRIC_MEANING]
    for j in jobs:
        ident = f"{j.job.server_name} / {j.job.job_id}"
        if j.inconsistent_fields:
            out.append(f"Documents of job {ident} disagree on {', '.join(j.inconsistent_fields)}; "
                       "the representative document was chosen deterministically and all are kept as evidence.")
        if j.slurm_node_listed is False:
            out.append(f"The mapped Slurm node is not listed in nodes_assigned of job {ident}; this is informational "
                       "and not a matching rule.")
    return tuple(out)


# ---- orchestration -------------------------------------------------------------------


@dataclass
class _Run:
    """Accumulates the audit trail while the stages run."""
    request: EventRequest
    stages: list[StageRecord]
    queries: list[dict]
    executions: list[dict]

    def record_execution(self, stage: str, execution) -> None:
        """Keep the query (with its REAL executed flag) and the execution block of a stage."""
        if execution is None:
            return
        self.queries.append(execution.query.as_dict())
        self.executions.append({"stage": stage, "executed": execution.query.executed, **execution.block})


def correlate(search_port: SearchPort, metric_port: mq.MetricPort | None, topology: TopologyFixture | None,
              request: EventRequest, *, registry: IndexRegistry | None = None,
              trace: ExecutionTrace | None = None,
              generator: QueryGenerator | None = None,
              query_stages: frozenset[str] = SOURCE_STAGES,
              max_job_documents: int = DEFAULT_MAX_JOB_DOCUMENTS) -> CorrelationResult:
    """Run the whole workflow for one request and return the structured result. Source problems never
    raise; they become STAGE_FAILED. Programming errors are not hidden."""
    dataset = request.dataset
    run = _Run(request, [], [], [])
    planned = query_stages | ({TOPOLOGY_STAGE} if JOB_STAGE in query_stages else set())

    def finish(status: CorrelationStatus, message: str, **kw) -> CorrelationResult:
        # Stages that never ran are listed, so a reader can see where the run stopped.
        ran = {s.stage for s in run.stages}
        stages = tuple(run.stages) + tuple(
            StageRecord(s, "not_run", "an earlier stage did not complete" if s in planned else "outside the query plan")
            for s in STAGES if s not in ran)
        return CorrelationResult(status=status.value, dataset=dataset, message=message,
                                 generated_queries=tuple(run.queries), executions=tuple(run.executions),
                                 stages=stages, assumptions=ASSUMPTIONS, **kw)

    def failed(failure: StageFailure, executed: bool | None, **kw) -> CorrelationResult:
        run.stages.append(StageRecord(failure.stage, "failed", failure.message, failure.code, executed))
        msg = (f"Correlation could not be completed: stage {failure.stage!r} failed ({failure.code}). "
               "No correlation findings are presented because a required stage did not complete.")
        return finish(CorrelationStatus.STAGE_FAILED, msg, failure=failure, failed_stage=failure.stage,
                      limitations=(LIMIT_POTENTIAL, LIMIT_LINKDOWN), **kw)

    # -- 1. event --------------------------------------------------------------------
    if trace is not None:
        trace.check(EVENT_STAGE)
    try:
        fetched = fetch_events(search_port, request, registry=registry, generator=generator)
    except (EventCorrelationError, RegistryError) as exc:
        return failed(StageFailure(EVENT_STAGE, getattr(exc, "code", "registry_error"), str(exc)), False)
    run.record_execution(EVENT_STAGE, fetched.execution)
    ex = fetched.execution
    executed = bool(ex and ex.query.executed)
    if not fetched.ok:
        return failed(fetched.failure, executed)

    selection = select_event(fetched.events, truncated=fetched.truncated)
    common = dict(selection=selection, event_exclusions=fetched.excluded)
    if selection.status is not EventSelectionStatus.SELECTED:
        outcome = {EventSelectionStatus.NO_EVENT: "completed_empty",
                   EventSelectionStatus.NEEDS_CLARIFICATION: "needs_clarification",
                   EventSelectionStatus.INCOMPLETE: "incomplete"}[selection.status]
        run.stages.append(StageRecord(EVENT_STAGE, outcome, selection.message, selection.status.value, executed))
        status = {EventSelectionStatus.NO_EVENT: CorrelationStatus.NO_EVENT,
                  EventSelectionStatus.NEEDS_CLARIFICATION: CorrelationStatus.NEEDS_CLARIFICATION,
                  EventSelectionStatus.INCOMPLETE: CorrelationStatus.INCOMPLETE}[selection.status]
        return finish(status, selection.message, limitations=(LIMIT_LINKDOWN,), **common)
    event: SlingshotEvent = selection.event
    run.stages.append(StageRecord(EVENT_STAGE, "completed", selection.message, None, executed))

    resolution: TopologyResolution | None = None
    job_result = JobFetchResult(failure=None)
    if JOB_STAGE in planned:
        if trace is not None:
            trace.check(TOPOLOGY_STAGE)
        if topology is None:
            return failed(StageFailure(TOPOLOGY_STAGE, "topology_not_configured", "Configure a topology mapping."),
                          None, event=event, **common)
        try:
            resolution = topology.resolve(dataset, event.neighbor, event.event_timestamp)
        except EventCorrelationError as exc:
            return failed(StageFailure(TOPOLOGY_STAGE, exc.code, str(exc)), None, event=event, **common)
        run.executions.append({"stage": TOPOLOGY_STAGE, "executed": None, "execution_status": resolution.status.value,
                               "source": "configured topology mapping (local)",
                               "resolved_time_range": {"instant": format_utc(event.event_timestamp)}})
        if resolution.status is not TopologyStatus.RESOLVED:
            run.stages.append(StageRecord(TOPOLOGY_STAGE, "unresolved", resolution.message, resolution.status.value, None))
            return finish(CorrelationStatus.TOPOLOGY_UNRESOLVED,
                          f"Topology resolution could not be completed ({resolution.status.value}): {resolution.message} "
                          "No mapping was assumed, so no jobs were queried.",
                          event=event, topology=resolution, limitations=(LIMIT_LINKDOWN,), **common)
        run.stages.append(StageRecord(TOPOLOGY_STAGE, "completed", resolution.message, None, None))
        if trace is not None:
            trace.check(JOB_STAGE)
        try:
            job_result = fetch_jobs(search_port, dataset, event, resolution, registry=registry,
                                    max_documents=max_job_documents, generator=generator)
        except (EventCorrelationError, RegistryError) as exc:
            return failed(StageFailure(JOB_STAGE, getattr(exc, "code", "registry_error"), str(exc)), False,
                          event=event, topology=resolution, **common)
        run.record_execution(JOB_STAGE, job_result.execution)
        executed = bool(job_result.execution and job_result.execution.query.executed)
        if not job_result.ok:
            return failed(job_result.failure, executed, event=event, topology=resolution, **common)
        run.stages.append(StageRecord(
            JOB_STAGE, "completed" if job_result.jobs else "completed_empty",
            f"{len(job_result.jobs)} overlapping job(s) from {job_result.documents_considered} document(s)", None, executed))

    metric_result = mq.MetricFetchResult()
    if METRIC_STAGE in planned:
        if trace is not None:
            trace.check(METRIC_STAGE)
        if metric_port is None:
            return failed(StageFailure(METRIC_STAGE, "metric_not_configured", "Configure the Prometheus source."),
                          False, event=event, topology=resolution, **common)
        try:
            metric_result = mq.fetch_metric(metric_port, dataset, event, generator=generator)
        except EventCorrelationError as exc:
            return failed(StageFailure(METRIC_STAGE, exc.code, str(exc)), False, event=event, topology=resolution, **common)
        run.record_execution(METRIC_STAGE, metric_result.execution)
        executed = bool(metric_result.execution and metric_result.execution.query.executed)
        if not metric_result.ok:
            return failed(metric_result.failure, executed, event=event, topology=resolution, **common)
        run.stages.append(StageRecord(
            METRIC_STAGE, "completed" if metric_result.evidence else "completed_empty",
            f"{len(metric_result.evidence)} elevated source sample(s) in {len(metric_result.series)} series", None, executed))

    if JOB_STAGE in planned and METRIC_STAGE in planned:
        code, text = assess(job_result.jobs, metric_result.evidence, presence=metric_result.sampling["presence"])
    elif JOB_STAGE in planned:
        code, text = (("potentially_affected", ASSESSMENT_AFFECTED) if job_result.jobs else
                      ("no_overlapping_job", "No overlapping Slurm job was found for the mapped node."))
    elif METRIC_STAGE in planned:
        if metric_result.evidence:
            code, text = "elevated_congestion", f"Same-port samples exceeded {ELEVATED_THRESHOLD} in the window."
        elif metric_result.sampling["presence"] == "present_in_window":
            code, text = "no_elevated_congestion", f"No source sample in the window exceeded {ELEVATED_THRESHOLD}."
        else:
            code, text = "congestion_unknown", "No source samples were returned for this port in the window."
    else:
        code, text = "event_selected", selection.message
    return finish(CorrelationStatus.COMPLETED, text, event=event, topology=resolution, jobs=job_result.jobs,
                  metric_evidence=metric_result.evidence, metric_series=metric_result.series,
                  metric_exclusions=metric_result.exclusions, job_exclusions=job_result.exclusions,
                  assessment_code=code, assessment=text, limitations=_limitations(job_result.jobs),
                  metric_basis=mq.BASIS_SAMPLE if metric_result.execution else None,
                  metric_sampling=metric_result.sampling, **common)
