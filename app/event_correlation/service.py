"""Agent-facing entry for the Slingshot LinkDown correlation workflow: deterministic routing,
question parsing, production wiring and the response envelope.

Routing is a plain keyword/regex decision in Python (no LLM). A question is routed here only if

  * `settings.event_correlation_enabled` is true, AND
  * the question explicitly names BOTH Slingshot and a LinkDown event (`slingshot` and `linkdown` /
    `link down` / `link-down`, case-insensitive, whole words).

Anything else returns `None` from `parse_question` and the agent continues down its normal path
unchanged. The workflow does NOT go through the generic pipeline, validator or `executor.execute_contract`
(decision D2): its queries are built in Python from closed templates and checked by `search.check_body`;
the generic guard cannot express the job-overlap range, and the stages are dependent, so a failure must
withhold findings rather than be isolated per entry. The existing OpenSearch and Prometheus HTTP clients
are reused through `ClientSearchPort` and `PrometheusClientPort`; no client is duplicated.

Which event? The workflow handles ONE event per request. The question must give the time to look at, as
ISO-8601 UTC timestamps ending in `Z`:
  * one timestamp  -> exactly that `EventTimestamp` (a window of zero width),
  * two timestamps -> the inclusive window from the first to the second,
  * none, or more than two, or an unparseable/inverted one -> nothing is queried and the response asks
    for the time (`needs_input`). A time is never guessed and the latest event is never picked silently.
`Port` and `Neighbor` narrow the search only when written as `port <id>` / `neighbor <id>`.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from app.config import Settings
from app.event_correlation.correlate import correlate
from app.event_correlation.dataset import DatasetContext
from app.event_correlation.errors import EventCorrelationError
from app.event_correlation.event_query import EventRequest
from app.event_correlation.formatter import format_result, result_to_dict
from app.event_correlation.metric_query import MetricPort, PrometheusClientPort
from app.event_correlation.models import CorrelationResult, CorrelationStatus
from app.event_correlation.search import ClientSearchPort, SearchPort
from app.event_correlation.timeutil import parse_utc
from app.event_correlation.topology import TopologyFixture
from app.opensearch_catalog.redaction import RedactionPolicy, safe_diagnostic

logger = logging.getLogger(__name__)

MODE = "event_correlation"

_SLINGSHOT = re.compile(r"\bslingshot\b", re.IGNORECASE)
_LINKDOWN = re.compile(r"\blink[\s_-]?down\b", re.IGNORECASE)
_ISO_UTC = re.compile(r"(?<![\dT:.-])\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z(?![\w])")
# Anything that LOOKS like a timestamp (a date, a clock time, a compact or epoch form, with or without an
# offset/zone), whether or not it is one we support. Every such token must be exactly a supported `_ISO_UTC`
# token; otherwise the question is rejected. Counting only the tokens that parse would let a question with one
# supported and one unsupported timestamp be read as a single-timestamp query.
_TIMESTAMP_LIKE = re.compile(
    r"(?<![\w:.+-])(?:"
    r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:[T ]\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:\s?(?:Z|z|UTC|GMT|[+-]\d{2}(?::?\d{2})?))?)?"
    r"|\d{8}T\d{4,6}(?:\.\d+)?[A-Za-z]?"
    r"|\d{1,2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:\s?(?:Z|z|UTC|GMT|[+-]\d{2}(?::?\d{2})?))?"
    r"|\d{10,13}(?:\.\d+)?"
    r")(?![\d])", re.IGNORECASE)
# A bare 10-13 digit number is read as an epoch timestamp (unsupported) UNLESS it is explicitly labelled as a job
# identifier ("job 1721585700", "job_id: 1721585700", "job-id=1721585700"): Slurm job ids can be that long.
_JOB_LABEL_BEFORE = re.compile(r"\bjob(?:[\s_-]*id)?[\s:=#]*$", re.IGNORECASE)
# A labelled identifier must contain a digit, so "port state" never yields the "port" 'state'.
_PORT = re.compile(r"\bport[\s:=]+(?=[A-Za-z0-9_.:-]*\d)([A-Za-z0-9][A-Za-z0-9_.:-]*)", re.IGNORECASE)
_NEIGHBOR = re.compile(r"\bneighbou?r[\s:=]+(?=[A-Za-z0-9_.:-]*\d)([A-Za-z0-9][A-Za-z0-9_.:-]*)", re.IGNORECASE)

TIME_HELP = ("Give the time of the LinkDown event as an ISO-8601 UTC timestamp ending in Z, for example "
             "'2026-07-21T18:15:00Z' (that exact EventTimestamp), or two timestamps for an inclusive window, "
             "for example 'between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Z'. You can add 'port <Port>' "
             "or 'neighbor <Neighbor>' to narrow the search.")


@dataclass(frozen=True)
class Intent:
    """What the question asked for. `problem_code` set means nothing can be queried yet."""
    window_start: str | None = None
    window_end: str | None = None
    port: str | None = None
    neighbor: str | None = None
    problem_code: str | None = None
    problem: str | None = None


def is_enabled(settings: Settings) -> bool:
    return bool(settings.event_correlation_enabled)


def _label(rx: re.Pattern, text: str) -> str | None:
    m = rx.search(text)
    return m.group(1).rstrip(".,:;-") if m else None


def _is_labelled_job_id(text: str, match: re.Match) -> bool:
    """True only for a plain digit string directly preceded by a job label. Dates, clock times and anything with
    a separator, offset or zone are never job ids, so this cannot excuse an unsupported timestamp."""
    token = match.group(0)
    return token.isdigit() and 10 <= len(token) <= 13 and bool(_JOB_LABEL_BEFORE.search(text[:match.start()]))


def parse_question(question: str) -> Intent | None:
    """None if the question is not an explicit Slingshot LinkDown question (the agent then does what it always
    did). Otherwise the parsed intent, possibly carrying a `problem` that says what is missing. Pure."""
    if not isinstance(question, str) or not (_SLINGSHOT.search(question) and _LINKDOWN.search(question)):
        return None
    port, neighbor = _label(_PORT, question), _label(_NEIGHBOR, question)
    stamps = _ISO_UTC.findall(question)
    supported = {m.span() for m in _ISO_UTC.finditer(question)}
    unsupported = [m.group(0) for m in _TIMESTAMP_LIKE.finditer(question)
                   if m.span() not in supported and not _is_labelled_job_id(question, m)]

    def problem(code: str, text: str) -> Intent:
        return Intent(port=port, neighbor=neighbor, problem_code=code, problem=f"{text} {TIME_HELP}")

    if unsupported:
        shown = ", ".join(repr(t[:40]) for t in unsupported[:3])
        return problem("unsupported_timestamp", f"The question contains a timestamp-like value that is not an "
                       f"ISO-8601 UTC timestamp ending in Z ({shown}); no time zone is assumed and nothing was queried.")
    if not stamps:
        return problem("time_required", "The question does not say when the LinkDown event happened.")
    if len(stamps) > 2:
        return problem("too_many_timestamps", f"The question contains {len(stamps)} timestamps; one or two are expected.")
    try:
        parsed = [parse_utc(s) for s in stamps]
    except EventCorrelationError as exc:
        return problem("invalid_timestamp", f"A timestamp could not be read ({exc}).")
    if len(parsed) == 2 and parsed[1] < parsed[0]:
        return problem("window_inverted", "The second timestamp is before the first.")
    return Intent(window_start=stamps[0], window_end=stamps[-1], port=port, neighbor=neighbor)


# ---- response envelope ---------------------------------------------------------------------

_ENUM_FAILURES = ("timeout", "endpoint_unreachable", "endpoint_error")


def execution_status(result: CorrelationResult) -> str:
    """The existing closed `execution_status` enum (execution-contract.md) for a whole run. The precise
    outcome is in `status` and `event_correlation`."""
    status = result.status
    if status == CorrelationStatus.COMPLETED.value:
        return "success"
    if status in (CorrelationStatus.NO_EVENT.value, CorrelationStatus.TOPOLOGY_UNRESOLVED.value):
        return "empty_result"
    if status == CorrelationStatus.STAGE_FAILED.value:
        code = result.failure.code if result.failure else ""
        return code if code in _ENUM_FAILURES else "endpoint_error"
    return "success"      # needs_clarification / incomplete: the sources answered; the answer is not a single event


def build_response(result: CorrelationResult, policy: RedactionPolicy) -> dict:
    """The agent's `result` payload for a workflow run. `execution` follows the existing block conventions;
    `event_correlation` is the structured evidence and `text` the user-facing rendering of the same data."""
    structured = result_to_dict(result, policy)
    status = execution_status(result)
    execution: dict[str, Any] = {
        "execution_status": status,
        "queries": [{"stage": q["stage"], "data_source": q["data_source"], "executed": q["executed"]}
                    for q in result.generated_queries],
    }
    if status != "success" or result.status != CorrelationStatus.COMPLETED.value:
        execution["error"] = structured["message"]
    return {"mode": MODE, "status": result.status, "execution": execution,
            "event_correlation": structured, "text": format_result(result, policy)}


def not_run_response(status: str, message: str, code: str) -> dict:
    """A request that could not start (missing time, missing configuration): no query was generated or sent."""
    return {"mode": MODE, "status": status, "reason": code,
            "execution": {"execution_status": "not_executed", "error": message, "queries": []},
            "event_correlation": None, "text": message}


# ---- run -----------------------------------------------------------------------------------


def load_topology(settings: Settings) -> TopologyFixture | str:
    """The configured fixture, or a message saying why there is none."""
    path = (settings.event_correlation_topology_path or "").strip()
    if not path:
        return ("The Slingshot correlation workflow is enabled but no topology mapping is configured "
                "(EVENT_CORRELATION_TOPOLOGY_PATH), so no mapping can be resolved and no query was run.")
    try:
        return TopologyFixture.from_json_file(path)
    except EventCorrelationError as exc:
        return safe_diagnostic(f"The topology mapping could not be loaded, so no query was run: {exc}",
                               RedactionPolicy()) or "The topology mapping could not be loaded."


def run(question: str, intent: Intent, settings: Settings, *, search_port: SearchPort | None = None,
        metric_port: MetricPort | None = None, topology: TopologyFixture | None = None) -> dict:
    """Run the workflow for a parsed intent and return the response payload. Blocking (HTTP): call it off the
    event loop. The ports and topology are injectable for tests; production uses the existing clients."""
    if intent.problem_code:
        return not_run_response("needs_input", intent.problem or TIME_HELP, intent.problem_code)
    if topology is None:
        loaded = load_topology(settings)
        if isinstance(loaded, str):
            return not_run_response("not_configured", loaded, "topology_not_configured")
        topology = loaded
    dataset = DatasetContext(settings.event_correlation_cluster)
    search_port = search_port or ClientSearchPort(settings)
    metric_port = metric_port or PrometheusClientPort(settings)
    try:
        request = EventRequest.create(dataset, intent.window_start, intent.window_end,
                                      port=intent.port, neighbor=intent.neighbor)
    except EventCorrelationError as exc:
        return not_run_response("needs_input", f"The request could not be understood: {exc} {TIME_HELP}", exc.code)
    result = correlate(search_port, metric_port, topology, request,
                       metric_step_seconds=settings.event_correlation_metric_step_seconds,
                       scrape_interval_seconds=settings.event_correlation_scrape_interval_seconds)
    return build_response(result, search_port.redaction_policy)
