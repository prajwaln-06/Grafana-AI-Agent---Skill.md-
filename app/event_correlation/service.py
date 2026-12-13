"""Validate routed LinkDown requests and run the staged evidence workflow."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from app.config import Settings
from app.event_correlation.correlate import SOURCE_STAGES, correlate
from app.event_correlation.dataset import DatasetContext
from app.event_correlation.errors import EventCorrelationError
from app.event_correlation.event_query import EventRequest
from app.event_correlation.execution import DeadlineExceeded, ExecutionTrace, TracedMetricAdapter, TracedSearchAdapter
from app.event_correlation.formatter import format_result, result_to_dict
from app.event_correlation.metric_query import MetricPort, PrometheusClientPort
from app.event_correlation.models import CorrelationResult, CorrelationStatus
from app.event_correlation.query_generation import QueryGenerator
from app.event_correlation.search import ClientSearchPort, SearchPort
from app.event_correlation.timeutil import parse_utc
from app.event_correlation.topology import TopologyFixture
from app.opensearch_catalog.redaction import RedactionPolicy, safe_diagnostic

MODE = "event_correlation"
REFERENCE = "references/event-correlation.md"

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
_SELECTOR = re.compile(r"\b(port(?:s)?|switch(?:es)?|neighbou?rs?)\b", re.IGNORECASE)
_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
_VALUE_PREFIX = re.compile(r"\s*(?:[:=]\s*|\bis\s+)?", re.IGNORECASE)
_CONTEXT = re.compile(r"\b(?:on|for|at|from|with|using|to|of)\s+(?:the\s+)?$", re.IGNORECASE)
_ARTICLE = re.compile(r"\b(?:the|a|an|its|same|that|this)\s+$", re.IGNORECASE)
_CONNECTOR = re.compile(r"\s*(?:,|/|&|\||\band\b|\bor\b|\bvs\.?\b|\bnot\b|\bexcept\b)\s*", re.IGNORECASE)
_NON_IDENTIFIERS = {"a", "an", "and", "at", "before", "between", "congestion", "connected", "during",
                   "event", "for", "has", "in", "is", "link", "linkdown", "logs", "metric", "metrics",
                   "neighbor", "neighbour", "of", "on", "or", "port", "state", "status", "switch",
                   "telemetry", "that", "the", "was", "which", "with", "showing", "health", "problems",
                   "utilization", "details", "failure", "errors", "uptime", "number", "type", "names",
                   "slurm", "jobs", "check", "show", "find", "compare", "there", "whether", "any",
                   "congested", "went", "going", "dropped", "had", "showed", "around"}
SELECTOR_HELP = "Name one identifier per selector (port, switch, or neighbor). Quote identifiers if needed."

TIME_HELP = ("Give the time of the LinkDown event as an ISO-8601 UTC timestamp ending in Z, for example "
             "'2026-07-21T18:15:00Z' (that exact EventTimestamp), or two timestamps for an inclusive window, "
             "for example 'between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Z'. You can add 'port <Port>' "
             "'switch <Switch>', or 'neighbor <Neighbor>' to narrow the search.")


@dataclass(frozen=True)
class Intent:
    """What the question asked for. `problem_code` set means nothing can be queried yet."""
    window_start: str | None = None
    window_end: str | None = None
    port: str | None = None
    neighbor: str | None = None
    switch: str | None = None
    problem_code: str | None = None
    problem: str | None = None


def _selector_values(question: str) -> tuple[dict[str, str], list[tuple[int, int]], str | None]:
    selectors: dict[str, str] = {}
    spans: list[tuple[int, int]] = []
    consumed = 0
    for marker in _SELECTOR.finditer(question):
        if marker.start() < consumed:
            continue
        label = marker[1].lower()
        kind = "port" if label.startswith("port") else "switch" if label.startswith("switch") else "neighbor"
        prefix = _VALUE_PREFIX.match(question, marker.end())
        start = prefix.end()
        lead = question[start:start + 1]
        bare = _VALUE.match(question, start)
        preceding = question[:marker.start()]
        context = bool(_CONTEXT.search(preceding))
        assigned = bool(prefix[0].strip())
        explicit = assigned or lead in ("'", '"', "`", "[", "{", "/", "<", "*", "@", "#", "?")
        identifier = bare and bare[0].lower() not in _NON_IDENTIFIERS
        if (explicit or identifier) and re.search(r"\b(?:not|except|other than)\s+(?:the\s+)?$",
                                                  preceding, re.IGNORECASE):
            return {}, [], f"The negative {kind} selector could not be applied safely."
        if _ARTICLE.search(preceding) and not explicit and (not identifier or bare[0].isalpha()):
            continue
        if not (context or explicit or identifier):
            continue
        if lead in ("'", '"'):
            end = question.find(lead, start + 1)
            if end < 0 or not _VALUE.fullmatch(question[start + 1:end]):
                return {}, [], f"The quoted {kind} selector is malformed."
            value = question[start + 1:end]
            finish = end + 1
        elif bare and bare[0].lower() not in _NON_IDENTIFIERS:
            value = bare[0].rstrip(".:")
            finish = bare.end()
        else:
            if context and not assigned and bare and bare[0].lower() in {"congestion", "telemetry", "metrics"}:
                continue
            return {}, [], f"The explicit {kind} selector could not be interpreted."
        tail = question[finish:]
        if tail and not (tail[0].isspace() or tail[0] in ".,;?!)/"):
            return {}, [], f"The explicit {kind} selector contains unsupported syntax."
        connector = _CONNECTOR.match(tail)
        if connector:
            following = tail[connector.end():]
            candidate = _VALUE.match(following)
            if following.startswith(("'", '"')) or (
                candidate and not _SELECTOR.fullmatch(candidate[0])
                and candidate[0].lower() not in _NON_IDENTIFIERS
            ):
                return {}, [], f"Multiple {kind} candidates were supplied."
        if kind in selectors and selectors[kind] != value:
            return {}, [], f"Conflicting {kind} selectors were supplied."
        selectors[kind] = value
        spans.append((start, finish))
        consumed = finish
    return selectors, spans, None


def _is_labelled_job_id(text: str, match: re.Match) -> bool:
    """True only for a plain digit string directly preceded by a job label. Dates, clock times and anything with
    a separator, offset or zone are never job ids, so this cannot excuse an unsupported timestamp."""
    token = match.group(0)
    return token.isdigit() and 10 <= len(token) <= 13 and bool(_JOB_LABEL_BEFORE.search(text[:match.start()]))


def literal_constraints(question: str) -> Intent:
    """Check literal times and labelled identifiers independently of the Router."""
    selectors, selector_spans, selector_problem = _selector_values(question)
    if selector_problem:
        return Intent(problem_code="ambiguous_selector", problem=f"{selector_problem} {SELECTOR_HELP}")
    def in_selector(match):
        return any(a <= match.start() and match.end() <= b for a, b in selector_spans)

    matches = [m for m in _ISO_UTC.finditer(question) if not in_selector(m)]
    stamps = [m[0] for m in matches]
    supported = {m.span() for m in matches}
    unsupported = [m.group(0) for m in _TIMESTAMP_LIKE.finditer(question)
                   if m.span() not in supported and not _is_labelled_job_id(question, m)
                   and not in_selector(m)]

    def problem(code: str, text: str) -> Intent:
        return Intent(**selectors, problem_code=code, problem=f"{text} {TIME_HELP}")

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
    return Intent(window_start=stamps[0], window_end=stamps[-1], **selectors)


def validate_router_intent(question: str, draft: object) -> Intent:
    """Accept the Router's proposed constraints only when supported by the question."""
    literals = literal_constraints(question)
    if literals.problem_code:
        return literals
    keys = {"window_start", "window_end", "port", "switch", "neighbor"}
    if not isinstance(draft, dict) or set(draft) - keys or (draft.get("window_start"), draft.get("window_end")) != (
        literals.window_start, literals.window_end
    ):
        return Intent(problem_code="unverified_time", problem=f"Confirm the requested event time. {TIME_HELP}")
    for name in ("port", "switch", "neighbor"):
        if draft.get(name) != getattr(literals, name):
            return Intent(problem_code="ambiguous_selector", problem=f"Confirm the {name} selector. {SELECTOR_HELP}")
    return Intent(**draft)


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
        if code in ("query_generation_failed", "query_validation_failed", "correlation_catalog_unavailable",
                    "correlation_metric_unavailable"):
            return "not_executed"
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


def _scope(settings: Settings) -> dict:
    target = settings.event_correlation_cluster.strip()
    sources = {}
    for source, cluster in (("opensearch", settings.event_correlation_opensearch_cluster),
                            ("prometheus", settings.event_correlation_prometheus_cluster)):
        declared = cluster.strip()
        sources[source] = {"status": "missing" if not declared else
                           "established" if declared == target else "mismatched",
                           "cluster": declared or None, "basis": "operator_assertion" if declared else None,
                           "backend_observed": False}
    return {"requested_cluster": target, "sources": sources}


def _valid_endpoint(url: str) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
        return parts.scheme in ("http", "https") and bool(parts.hostname) and (port is None or port > 0)
    except ValueError:
        return False


def timeout_response(trace: ExecutionTrace) -> dict:
    stage, requests, stages = trace.timeout_details()
    message = (f"The correlation deadline expired during {stage}. "
               "An in-flight request may still be running. Later correlation stages will not start.")
    return {"mode": MODE, "status": "stage_failed", "reason": "timeout", "text": message,
            "execution": {"execution_status": "timeout", "error": message, "requests": requests,
                          "queries": [{"stage": call["stage"], "executed": call["executed"],
                                       "parameters": call["parameters"]}
                                      for call in requests if call["kind"] == "data_query"],
                          "stages": stages},
            "event_correlation": {"status": "stage_failed", "findings_presented": False, "stages": stages,
                                  "failure": {"code": "timeout", "stage": stage, "message": message}}}


def run(intent: Intent, settings: Settings, *, generator: QueryGenerator,
        search_port: SearchPort | None = None,
        metric_port: MetricPort | None = None, topology: TopologyFixture | None = None,
        trace: ExecutionTrace | None = None, query_stages: frozenset[str] = SOURCE_STAGES) -> dict:
    """Validate the deployment and run one correlation within a shared deadline."""
    if intent.problem_code:
        status = "needs_clarification" if intent.problem_code == "ambiguous_selector" else "needs_input"
        return not_run_response(status, intent.problem or TIME_HELP, intent.problem_code)
    trace = trace or ExecutionTrace(settings.pipeline_timeout_seconds)
    scope = _scope(settings)
    sources = scope["sources"]
    required_sources = {"opensearch", "prometheus"} if "metric_query" in query_stages else {"opensearch"}
    if not scope["requested_cluster"] or any(sources[name]["status"] != "established" for name in required_sources):
        summary = ", ".join(f"{name}: {source['status']}" for name, source in sources.items())
        message = (f"Dataset scope is unavailable for the requested cluster ({summary}). "
                   "Configure each source cluster independently. No source was queried.")
        return {**not_run_response("not_configured", message, "dataset_scope_unresolved"), "dataset_scope": scope}

    invalid_endpoints = [label for name, label in (("opensearch", "OpenSearch"), ("prometheus", "Prometheus"))
                         if name in required_sources and not _valid_endpoint(getattr(settings, f"{name}_url"))]
    if invalid_endpoints:
        message = f"Configure a valid HTTP or HTTPS endpoint for {', '.join(invalid_endpoints)}."
        return {**not_run_response("not_configured", message, "invalid_source_endpoint"), "dataset_scope": scope}
    if "job_query" in query_stages and topology is None:
        loaded = load_topology(settings)
        if isinstance(loaded, str):
            return {**not_run_response("not_configured", loaded, "topology_not_configured"), "dataset_scope": scope}
        topology = loaded
    dataset = DatasetContext(scope["requested_cluster"])
    search = TracedSearchAdapter(search_port, trace) if search_port is not None else ClientSearchPort(settings, trace)
    metric = None
    if "metric_query" in query_stages:
        metric = TracedMetricAdapter(metric_port, trace) if metric_port is not None else PrometheusClientPort(settings, trace)
    try:
        request = EventRequest.create(dataset, intent.window_start, intent.window_end,
                                      port=intent.port, neighbor=intent.neighbor, switch=intent.switch)
    except EventCorrelationError as exc:
        return not_run_response("needs_input", f"The request could not be understood: {exc} {TIME_HELP}", exc.code)
    try:
        result = correlate(search, metric, topology, request, trace=trace, generator=generator,
                           query_stages=query_stages)
        stage = next((s.stage for s in reversed(result.stages) if s.outcome != "not_run"), "configuration")
        trace.check(stage)
    except DeadlineExceeded:
        return {**timeout_response(trace), "dataset_scope": scope}
    payload = build_response(result, search.redaction_policy)
    payload["dataset_scope"] = scope
    payload["execution"]["requests"] = trace.snapshot()
    if payload["execution"]["requests"]:
        payload["text"] += "\nSource requests\n"
    for call in payload["execution"]["requests"]:
        retry = ' (retry)' if call['retry'] else ''
        payload['text'] += f"  {call['stage']} {call['kind']}{retry}: {call['status']}\n"
    if trace.remaining() <= 0:
        return {**timeout_response(trace), "dataset_scope": scope}
    return payload
