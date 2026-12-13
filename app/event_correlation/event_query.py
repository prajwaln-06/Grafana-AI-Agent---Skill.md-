"""Event query skill (skill 2) and event selection.

Generates a query against `slingshot_portstate` for edge-port `LinkDown` events,
executes it through the search port, re-checks every returned document in Python, and
selects one event: none -> no-event result, one -> selected, several -> ask the user.
The event time is `EventTimestamp`; `@timestamp` is never used for it.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from app.event_correlation.dataset import DatasetContext
from app.event_correlation.errors import EventCorrelationError, InvalidRecordError
from app.event_correlation.fields import PhysicalFields, fetch_physical_fields
from app.event_correlation.models import EDGE_PORT_TYPE, LINK_DOWN_STATE, SlingshotEvent, StageFailure
from app.event_correlation.query_generation import QueryGenerator
from app.event_correlation.registry import PORTSTATE_PATTERN_ID, get_event_registry, require_pattern
from app.event_correlation.schema import SLINGSHOT_PORTSTATE
from app.event_correlation.search import GeneratedQuery, SearchExecution, SearchPort, check_evidence_filters, run_search
from app.event_correlation.timeutil import format_utc, parse_utc
from app.opensearch_catalog.registry import IndexRegistry, PatternEntry

STAGE = "event_query"
DEFAULT_MAX_EVENTS = 100
DATE_FIELDS = ("EventTimestamp",)
MAX_CANDIDATES_SHOWN = 10


class EventQueryError(EventCorrelationError):
    code = "invalid_event_request"


@dataclass(frozen=True)
class EventRequest:
    """Which events to look for. `port` / `neighbor` narrow the search when the user names them."""
    dataset: DatasetContext
    window_start: datetime
    window_end: datetime
    port: str | None = None
    neighbor: str | None = None
    max_events: int = DEFAULT_MAX_EVENTS
    switch: str | None = None

    @classmethod
    def create(cls, dataset: DatasetContext, window_start, window_end, *, port: str | None = None,
               neighbor: str | None = None, switch: str | None = None, max_events: int = DEFAULT_MAX_EVENTS) -> "EventRequest":
        start, end = parse_utc(window_start, "window_start"), parse_utc(window_end, "window_end")
        if end < start:
            raise EventQueryError("window_end is before window_start")
        for name, val in (("port", port), ("neighbor", neighbor), ("switch", switch)):
            if val is not None and (not isinstance(val, str) or not val.strip()):
                raise EventQueryError(f"{name} must be a non-empty string when given")
        if isinstance(max_events, bool) or not isinstance(max_events, int) or not 2 <= max_events <= 500:
            raise EventQueryError("max_events must be an integer between 2 and 500")
        return cls(dataset, start, end, port, neighbor, max_events, switch)


def _check_window(request: EventRequest, entry: PatternEntry) -> None:
    window = request.window_end - request.window_start
    if window.total_seconds() > entry.max_window_seconds:
        raise EventQueryError(f"the window is longer than the allowed {entry.max_window}; it was not shortened")


def build_event_query(request: EventRequest, fields: PhysicalFields, entry: PatternEntry) -> GeneratedQuery:
    _check_window(request, entry)
    ts = fields.date("EventTimestamp")
    filters: list[dict] = [
        {"term": {fields.exact("PortType"): EDGE_PORT_TYPE}},
        {"term": {fields.exact("PortState"): LINK_DOWN_STATE}},
    ]
    if request.port is not None:
        filters.append({"term": {fields.exact("Port"): request.port}})
    if request.switch is not None:
        filters.append({"term": {fields.exact("Switch"): request.switch}})
    if request.neighbor is not None:
        filters.append({"term": {fields.exact("Neighbor"): request.neighbor}})
    filters.append({"range": {ts: {"gte": format_utc(request.window_start), "lte": format_utc(request.window_end)}}})
    body = {
        "track_total_hits": True,
        "size": request.max_events,
        "_source": list(entry.output_projection),
        "sort": [{ts: {"order": "asc"}}],
        "query": {"bool": {"filter": filters}},
    }
    return GeneratedQuery(stage=STAGE, pattern_id=entry.pattern_id, index_pattern=entry.index_pattern, body=body,
                          dataset=request.dataset,
                          purpose="edge-port LinkDown events by EventTimestamp (not @timestamp)")


@dataclass(frozen=True)
class EventFetchResult:
    request: EventRequest
    failure: StageFailure | None
    events: tuple[SlingshotEvent, ...] = ()
    excluded: tuple[tuple[str, str], ...] = ()   # (reason, source id) for documents dropped by the Python re-check
    execution: SearchExecution | None = None
    physical_fields: PhysicalFields | None = None
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.failure is None


def fetch_events(port: SearchPort, request: EventRequest, *, registry: IndexRegistry | None = None,
                 generator: QueryGenerator | None = None) -> EventFetchResult:
    """Generate, execute and validate the event query. Source problems become a StageFailure;
    zero matching events is a successful, empty result."""
    registry = registry or get_event_registry()
    entry = require_pattern(registry, PORTSTATE_PATTERN_ID)

    def fail(code: str, message: str, **kw) -> EventFetchResult:
        return EventFetchResult(request=request, failure=StageFailure(STAGE, code, message), **kw)

    try:
        selectors = {name: value for name, value in (("Port", request.port), ("Switch", request.switch),
                                                       ("Neighbor", request.neighbor)) if value is not None}
        exact = ("PortType", "PortState", *selectors)
        fields = fetch_physical_fields(port, SLINGSHOT_PORTSTATE, entry, exact=exact, dates=DATE_FIELDS)
        if generator is None:
            query = build_event_query(request, fields, entry)
        else:
            _check_window(request, entry)
            values = {"PortType": EDGE_PORT_TYPE, "PortState": LINK_DOWN_STATE, **selectors}
            start, end = format_utc(request.window_start), format_utc(request.window_end)
            body = generator.generate(STAGE, {
                "index": entry.index_pattern, "fields": fields.as_dict(),
                "required_values": values, "window_start": start, "window_end": end,
                "projection": entry.output_projection, "size": request.max_events,
            }, lambda draft: check_evidence_filters(
                draft, entry, fields=fields, max_size=request.max_events,
                terms={fields.exact(name): value for name, value in values.items()},
                ranges={fields.date("EventTimestamp"): {"gte": start, "lte": end}},
            ))
            query = GeneratedQuery(STAGE, entry.pattern_id, entry.index_pattern, body, request.dataset,
                                   "Find edge-port LinkDown events by occurrence time")
    except EventCorrelationError as exc:
        return fail(exc.code, str(exc))

    execution = run_search(port, entry, query, fields=fields, resolved_time_range={
        "start": format_utc(request.window_start), "end": format_utc(request.window_end)})
    if not execution.ok:
        return fail(execution.status, execution.error or "the event query could not be run",
                    execution=execution, physical_fields=fields)

    events: list[SlingshotEvent] = []
    excluded: list[tuple[str, str]] = []
    for hit in execution.hits:
        try:
            ev = SlingshotEvent.from_source(hit.source, request.dataset, source_index=hit.index, source_id=hit.id)
        except InvalidRecordError as exc:
            return fail("invalid_source_record", f"document {hit.id!r} in the event results is invalid: {exc}",
                        execution=execution, physical_fields=fields)
        ident = hit.id or ""
        if not ev.is_edge_link_down:
            excluded.append(("not_edge_linkdown", ident))
        elif not request.window_start <= ev.event_timestamp <= request.window_end:
            excluded.append(("outside_window", ident))
        elif request.port is not None and ev.port != request.port:
            excluded.append(("port_mismatch", ident))
        elif request.switch is not None and ev.switch != request.switch:
            excluded.append(("switch_mismatch", ident))
        elif request.neighbor is not None and ev.neighbor != request.neighbor:
            excluded.append(("neighbor_mismatch", ident))
        else:
            events.append(ev)
    return EventFetchResult(request=request, failure=None, events=tuple(events), excluded=tuple(excluded),
                            execution=execution, physical_fields=fields, truncated=execution.truncated)


# ---- selection --------------------------------------------------------------------


class EventSelectionStatus(str, Enum):
    NO_EVENT = "no_event"
    INCOMPLETE = "incomplete"
    SELECTED = "selected"
    NEEDS_CLARIFICATION = "needs_clarification"


@dataclass(frozen=True)
class EventSelection:
    status: EventSelectionStatus
    event: SlingshotEvent | None
    candidates: tuple[SlingshotEvent, ...]
    duplicates: tuple[SlingshotEvent, ...]  # other documents describing the selected event
    message: str

    def as_dict(self) -> dict:
        return {"status": self.status.value, "message": self.message,
                "event": None if self.event is None else self.event.as_dict(),
                "candidates": [c.as_dict() for c in self.candidates],
                "duplicate_documents": [d.as_dict() for d in self.duplicates]}


def _identity(e: SlingshotEvent) -> tuple:
    return (e.event_timestamp, e.switch, e.port, e.neighbor)


def select_event(events: tuple[SlingshotEvent, ...] | list[SlingshotEvent], *,
                 truncated: bool = False) -> EventSelection:
    """An incomplete (truncated) result is checked first: with no candidates it is INCOMPLETE, never
    NO_EVENT. Otherwise: no event -> NO_EVENT. One distinct event -> SELECTED. Several -> NEEDS_CLARIFICATION: the
    latest is never picked silently. Documents identical in (EventTimestamp, Switch, Port, Neighbor)
    are one event; the extra documents are kept as evidence."""
    ordered = sorted(events, key=lambda e: (_identity(e), e.source_id or ""))
    groups: dict[tuple, list[SlingshotEvent]] = {}
    for e in ordered:
        groups.setdefault(_identity(e), []).append(e)
    distinct = tuple(g[0] for g in groups.values())
    if not distinct and truncated:
        # An incomplete result is never a definitive absence of events.
        return EventSelection(EventSelectionStatus.INCOMPLETE, None, (), (),
                              "The event results are incomplete (the source reported more matching documents "
                              "than were usable), so the absence of an event cannot be concluded. Narrow the "
                              "time window or name the port or neighbor.")
    if not distinct:
        return EventSelection(EventSelectionStatus.NO_EVENT, None, (), (),
                              "No edge-port LinkDown event matched the request.")
    if len(distinct) == 1 and not truncated:
        only = distinct[0]
        return EventSelection(EventSelectionStatus.SELECTED, only, distinct, tuple(groups[_identity(only)][1:]),
                              "One matching LinkDown event was found.")
    shown = distinct[:MAX_CANDIDATES_SHOWN]
    lines = "; ".join(f"{format_utc(c.event_timestamp)} {c.switch}/{c.port} (neighbor {c.neighbor})" for c in shown)
    more = f" and {len(distinct) - len(shown)} more" if len(distinct) > len(shown) else ""
    why = ("More matching documents exist than were returned, so the event cannot be identified uniquely"
           if truncated and len(distinct) == 1 else f"{len(distinct)} LinkDown events match")
    return EventSelection(EventSelectionStatus.NEEDS_CLARIFICATION, None, distinct, (),
                          f"{why}. Which event do you mean? Candidates: {lines}{more}.")
