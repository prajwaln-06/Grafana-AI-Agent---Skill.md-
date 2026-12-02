"""Deterministic event-level correlation orchestration (skill 5, the engine).

    select event -> resolve topology -> fetch jobs -> fetch metric -> assess

Each stage is the existing, separately tested function (`fetch_events` / `select_event`,
`TopologyFixture.resolve`, `fetch_jobs`, `fetch_metric`); this module only sequences them,
records what happened, and combines their evidence. It adds NO rule of its own: overlap,
deduplication, window and threshold decisions stay in `rules.py`, `job_query.py` and
`metric_query.py`, and nothing here is decided by a model.

Outcomes (`CorrelationStatus`):
  COMPLETED            every stage ran; findings are populated (they may legitimately be empty)
  NO_EVENT             a completed, valid "no matching LinkDown event" result
  NEEDS_CLARIFICATION  several events (or one event with truncated results); nothing is picked
  INCOMPLETE           event results were truncated with no usable candidate; absence is not concluded
  TOPOLOGY_UNRESOLVED  no valid mapping, or an ambiguous one; no mapping is assumed, later stages do not run
  STAGE_FAILED         a source failed, was incomplete or malformed; findings from stages that did
                       complete are WITHHELD, never presented as a partial correlation

The metric stage needs only the event, but it still runs after the topology and job stages: the
correlation answers both questions together, and a run that stopped early reports that it did.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.event_correlation import metric_query as mq
from app.event_correlation.errors import EventCorrelationError
from app.event_correlation.event_query import EventRequest, EventSelectionStatus, fetch_events, select_event
from app.event_correlation.job_query import DEFAULT_MAX_JOB_DOCUMENTS, fetch_jobs
from app.event_correlation.models import (
    CorrelationResult, CorrelationStatus, JobEvidence, MetricEvidence, SlingshotEvent, StageFailure, StageRecord,
    TopologyResolution, TopologyStatus,
)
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
LIMIT_BACKEND_SCOPE = ("Cluster scope is dataset metadata and the Prometheus-compatible backend is assumed to be "
                       "scoped to it by configuration; this cannot be verified from the metric labels, which "
                       "carry no cluster.")
LIMIT_METRIC_MEANING = ("The metric's exact meaning, deployed labels, units and aggregation semantics are "
                        "unconfirmed; the threshold, window and values are synthetic.")

ASSUMPTIONS = (
    "All data is synthetic. Cluster scope is dataset metadata; no `cluster` field or label is read or invented.",
    "Event time is EventTimestamp, not @timestamp. Only edge-port LinkDown records are considered (case-sensitive).",
    "The topology mapping is a synthetic fixture, valid when valid_from <= EventTimestamp < valid_until; the "
    "Neighbor is never converted to a node by string manipulation.",
    "A job overlaps the event if start_time <= EventTimestamp < end_time, matched on the mapped server_name and "
    "geoname. Job identity for this synthetic dataset is (server_name, job_id); the documents of one job are kept.",
    f"A metric sample is elevated if its value is strictly greater than {ELEVATED_THRESHOLD} (exercise threshold). "
    "It is associated with the event if its location equals the event's complete Port and its timestamp is within "
    "five minutes before, or at, the event (both bounds inclusive). The metric's switch label is not equated with "
    "the event's Switch.",
    "The metric is queried twice over the same range and step: the document's expression, and a timestamp() "
    "companion that recovers each returned sample's own timestamp. The value threshold and the window are applied "
    "in Python to that source sample. " + mq.TIMESTAMP_SEMANTICS_NOTE,
)

ASSESSMENT_CODES = {
    (True, True): "potentially_affected_with_elevated_congestion",
    (True, False): "potentially_affected_no_elevated_congestion",
    (False, True): "no_overlapping_job_elevated_congestion",
    (False, False): "no_overlapping_job_no_elevated_congestion",
}
EVALUATION_ONLY_SUFFIX = "_evaluation_time_only"


def _negative_qualifier(coverage: str, step_seconds: int | None, scrape_interval_seconds: int | None) -> str:
    """How far a 'nothing found' result can be trusted. It never says every sample was checked unless the step
    is known not to be coarser than the scrape interval, and even then only 'at the evaluated points'."""
    step = f"step {step_seconds}s" if step_seconds else "step not recorded"
    if coverage == mq.COVERAGE_CONFIRMED:
        return (f"No elevated sample (> {ELEVATED_THRESHOLD}) was found at the evaluated points ({step}, not coarser "
                f"than the {scrape_interval_seconds}s scrape interval).")
    why = ("observed samples were spaced closer than the step" if coverage == mq.COVERAGE_DOUBTFUL
           else "scrape interval not confirmed")
    return (f"No elevated value (> {ELEVATED_THRESHOLD}) was found at the evaluated points ({step}; {why}). Samples "
            f"between evaluation points are not guaranteed to have been checked, so this does not show that no "
            f"sample in the window exceeded {ELEVATED_THRESHOLD}.")


def assess(jobs: tuple[JobEvidence, ...] | list[JobEvidence],
           metric_evidence: tuple[MetricEvidence, ...] | list[MetricEvidence], *,
           basis: str = mq.BASIS_SAMPLE, coverage: str = mq.COVERAGE_UNKNOWN, step_seconds: int | None = None,
           scrape_interval_seconds: int | None = None) -> tuple[str, str]:
    """The assessment wording for a COMPLETED run. Pure; it never states causation, failure or slowdown.
    Evaluation-time-only metric evidence is never described as a raw sample inside the window, and a negative
    metric result is qualified by the evaluation-step coverage."""
    has_jobs, has_metric = bool(jobs), bool(metric_evidence)
    code = ASSESSMENT_CODES[(has_jobs, has_metric)]
    eval_only = has_metric and basis == mq.BASIS_EVALUATION
    if eval_only:
        code += EVALUATION_ONLY_SUFFIX
    caveat = (f" An elevated value (> {ELEVATED_THRESHOLD}) was returned at evaluation time(s) inside the window, but "
              "its source sample time could not be established, so it is not claimed that an elevated sample itself "
              "occurred in the window.")
    negative = _negative_qualifier(coverage, step_seconds, scrape_interval_seconds)
    if has_jobs and has_metric:
        text = ASSESSMENT_AFFECTED + (caveat if eval_only else "")
    elif has_jobs:
        text = f"{ASSESSMENT_AFFECTED} {negative}"
    elif has_metric:
        found = (caveat.strip() if eval_only else
                 f"Elevated congestion samples (> {ELEVATED_THRESHOLD}) were found on the same port in the window.")
        text = ("No overlapping Slurm job was found for the mapped node, so no job is reported as potentially "
                f"affected. {found} This does not establish causation or performance degradation.")
    else:
        text = (f"No overlapping Slurm job was found. {negative} This is limited to the data sources and rules used.")
    return code, text


def _limitations(jobs: tuple[JobEvidence, ...], metric: mq.MetricFetchResult) -> tuple[str, ...]:
    out = [LIMIT_POTENTIAL, LIMIT_LINKDOWN, LIMIT_CONGESTION, LIMIT_SUCCESS, LIMIT_BACKEND_SCOPE, LIMIT_METRIC_MEANING]
    sampling = metric.sampling
    if sampling.get("coverage") != mq.COVERAGE_CONFIRMED:
        spacing = sampling.get("observed_sample_spacing") or {}
        observed = (f" The samples actually observed were spaced {spacing['min_gap_seconds']}s to "
                    f"{spacing['max_gap_seconds']}s apart (an observation, not a verified scrape interval)."
                    if spacing.get("min_gap_seconds") is not None else "")
        out.append(
            f"The evaluation step ({sampling.get('step_seconds')}s) is not justified by a confirmed scrape interval: the "
            "existing Prometheus client cannot read it from the backend. A sample replaced by a newer one before the "
            "next evaluation point is never returned, so finding no elevated value does not show that every sample in "
            "the window was checked." + observed)
    if metric.basis == mq.BASIS_EVALUATION:
        reason = (sampling.get("recovery") or {}).get("reason") or "unknown reason"
        out.append(f"Source sample times could not be recovered ({reason}). Metric evidence is evaluation-time only: "
                   "Prometheus lookback may have carried an older sample, possibly from before the window, to the "
                   "evaluation time.")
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


def correlate(search_port: SearchPort, metric_port: mq.MetricPort, topology: TopologyFixture,
              request: EventRequest, *, registry: IndexRegistry | None = None,
              metric_step_seconds: int = mq.DEFAULT_STEP_SECONDS,
              scrape_interval_seconds: int | None = None,
              max_job_documents: int = DEFAULT_MAX_JOB_DOCUMENTS) -> CorrelationResult:
    """Run the whole workflow for one request and return the structured result. Source problems never
    raise; they become STAGE_FAILED. Programming errors are not hidden."""
    dataset = request.dataset
    run = _Run(request, [], [], [])

    def finish(status: CorrelationStatus, message: str, **kw) -> CorrelationResult:
        # Stages that never ran are listed, so a reader can see where the run stopped.
        ran = {s.stage for s in run.stages}
        stages = tuple(run.stages) + tuple(
            StageRecord(s, "not_run", "an earlier stage did not complete") for s in STAGES if s not in ran)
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
    try:
        fetched = fetch_events(search_port, request, registry=registry)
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

    # -- 2. topology -----------------------------------------------------------------
    try:
        resolution: TopologyResolution = topology.resolve(dataset, event.neighbor, event.event_timestamp)
    except EventCorrelationError as exc:
        return failed(StageFailure(TOPOLOGY_STAGE, exc.code, str(exc)), None, event=event, **common)
    run.executions.append({"stage": TOPOLOGY_STAGE, "executed": None, "execution_status": resolution.status.value,
                           "source": "topology fixture (synthetic, local)",
                           "resolved_time_range": {"instant": format_utc(event.event_timestamp)}})
    if resolution.status is not TopologyStatus.RESOLVED:
        run.stages.append(StageRecord(TOPOLOGY_STAGE, "unresolved", resolution.message, resolution.status.value, None))
        return finish(CorrelationStatus.TOPOLOGY_UNRESOLVED,
                      f"Topology resolution could not be completed ({resolution.status.value}): {resolution.message} "
                      "No mapping was assumed, so no jobs were queried.",
                      event=event, topology=resolution, limitations=(LIMIT_LINKDOWN,), **common)
    run.stages.append(StageRecord(TOPOLOGY_STAGE, "completed", resolution.message, None, None))

    # -- 3. jobs ---------------------------------------------------------------------
    try:
        job_result = fetch_jobs(search_port, dataset, event, resolution, registry=registry,
                                max_documents=max_job_documents)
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

    # -- 4. metric -------------------------------------------------------------------
    try:
        metric_result = mq.fetch_metric(metric_port, dataset, event, step_seconds=metric_step_seconds,
                                        scrape_interval_seconds=scrape_interval_seconds)
    except EventCorrelationError as exc:
        return failed(StageFailure(METRIC_STAGE, exc.code, str(exc)), False, event=event, topology=resolution, **common)
    run.record_execution(METRIC_STAGE, metric_result.execution)
    run.record_execution(mq.COMPANION_STAGE, metric_result.companion)
    executed = bool(metric_result.execution and metric_result.execution.query.executed)
    if not metric_result.ok:
        # The job stage did complete, but its findings are withheld: a partial correlation is not presented.
        return failed(metric_result.failure, executed, event=event, topology=resolution, **common)
    run.stages.append(StageRecord(
        METRIC_STAGE, "completed" if metric_result.evidence else "completed_empty",
        f"{len(metric_result.evidence)} elevated observation(s) in {len(metric_result.series)} series "
        f"(timestamp basis: {metric_result.basis}; coverage: {metric_result.sampling.get('coverage')})", None, executed))

    # -- 5. assess -------------------------------------------------------------------
    code, text = assess(job_result.jobs, metric_result.evidence, basis=metric_result.basis,
                        coverage=metric_result.sampling.get("coverage", mq.COVERAGE_UNKNOWN),
                        step_seconds=metric_result.sampling.get("step_seconds"),
                        scrape_interval_seconds=scrape_interval_seconds)
    return finish(CorrelationStatus.COMPLETED, text, event=event, topology=resolution, jobs=job_result.jobs,
                  metric_evidence=metric_result.evidence, metric_series=metric_result.series,
                  metric_exclusions=metric_result.exclusions, job_exclusions=job_result.exclusions,
                  assessment_code=code, assessment=text, limitations=_limitations(job_result.jobs, metric_result),
                  metric_basis=metric_result.basis, metric_sampling=metric_result.sampling, **common)
