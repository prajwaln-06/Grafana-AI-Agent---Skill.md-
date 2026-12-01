"""Batch 2: registry, physical fields, the event query skill, execution and event selection."""
import json
from types import SimpleNamespace

import pytest

from app import opensearch_client
from app.event_correlation import DatasetContext, DatasetScopeError, SlingshotEvent
from app.event_correlation.event_query import (
    EventQueryError, EventRequest, EventSelectionStatus, build_event_query, fetch_events, select_event,
)
from app.event_correlation.fields import FieldResolutionError, resolve_physical_fields
from app.event_correlation.local_adapter import LocalSearchAdapter
from app.event_correlation.registry import (
    JOBS_PATTERN_ID, PORTSTATE_PATTERN_ID, get_event_registry, require_pattern,
)
from app.event_correlation.schema import SLINGSHOT_PORTSTATE
from app.event_correlation.search import ClientSearchPort, GeneratedQuery, check_body, run_search
from app.opensearch_catalog.registry import DEFAULT_REGISTRY_PATH, RegistryError, load_registry
from tests.event_correlation_fixtures import DS, EVENT, adapter, event, portstate_mapping

START, END = "2026-07-21T18:00:00Z", "2026-07-21T19:00:00Z"
REG = get_event_registry()
ENTRY = require_pattern(REG, PORTSTATE_PATTERN_ID)


def req(**kw):
    return EventRequest.create(DS, kw.pop("start", START), kw.pop("end", END), **kw)


# ---- registry ---------------------------------------------------------------------

def test_registry_registers_the_documented_index_with_event_timestamp_as_time_field():
    assert ENTRY.index_pattern == "slingshot_portstate" and ENTRY.enabled
    assert ENTRY.time_field == "EventTimestamp"
    assert set(ENTRY.display_time_fields) == {"TimeStamp", "@timestamp"}
    assert set(ENTRY.output_projection) == {"Switch", "Port", "PortType", "Neighbor", "PortState",
                                            "EventTimestamp", "TimeStamp", "@timestamp"}
    assert "@timestamp" not in ENTRY.queryable_fields


def test_registry_fields_match_the_data_dictionary():
    from app.event_correlation.schema import fields_for
    assert set(ENTRY.output_projection) == {f.name for f in fields_for(SLINGSHOT_PORTSTATE)}
    jobs = require_pattern(REG, JOBS_PATTERN_ID)
    assert jobs.index_pattern == "slurm_jobs-*"
    assert set(jobs.output_projection) == {f.name for f in fields_for("slurm_jobs-*")}


def test_shared_registry_is_unchanged_and_unknown_patterns_are_refused():
    shared = load_registry(DEFAULT_REGISTRY_PATH)
    assert {p.pattern_id for p in shared.patterns} == {"fabric_health", "controller_log", "ilo_events"}
    with pytest.raises(RegistryError):
        require_pattern(REG, "fabric_health")


# ---- physical field resolution -----------------------------------------------------

def test_exact_fields_resolve_per_mapping_never_assumed():
    kw = resolve_physical_fields(SLINGSHOT_PORTSTATE, ENTRY, portstate_mapping("keyword"),
                                 exact=("PortState", "Port"), dates=("EventTimestamp",))
    assert kw.exact("PortState") == "PortState" and kw.date("EventTimestamp") == "EventTimestamp"
    txt = resolve_physical_fields(SLINGSHOT_PORTSTATE, ENTRY, portstate_mapping("text_keyword"),
                                  exact=("PortState", "Port"), dates=("EventTimestamp",))
    assert txt.exact("PortState") == "PortState.keyword" and txt.exact("Port") == "Port.keyword"


def test_text_field_without_keyword_subfield_cannot_be_matched_exactly():
    with pytest.raises(FieldResolutionError, match="PortState"):
        resolve_physical_fields(SLINGSHOT_PORTSTATE, ENTRY, portstate_mapping("text_only"),
                                exact=("PortState",), dates=("EventTimestamp",))


def test_non_date_or_undocumented_fields_are_rejected():
    with pytest.raises(FieldResolutionError, match="not a usable date field"):
        resolve_physical_fields(SLINGSHOT_PORTSTATE, ENTRY, portstate_mapping(), exact=(), dates=("Port",))
    with pytest.raises(FieldResolutionError, match="not a documented field"):
        resolve_physical_fields(SLINGSHOT_PORTSTATE, ENTRY, portstate_mapping(), exact=("cluster",), dates=())


@pytest.mark.parametrize("bad", [None, {}])
def test_unusable_mapping_response_is_an_error(bad):
    with pytest.raises(FieldResolutionError):
        resolve_physical_fields(SLINGSHOT_PORTSTATE, ENTRY, bad, exact=("Port",), dates=())


# ---- query generation --------------------------------------------------------------

def test_generated_query_selects_edge_linkdown_by_EventTimestamp():
    a = adapter([event()])
    r = fetch_events(a, req())
    q = r.execution.query
    assert q.index_pattern == "slingshot_portstate" and q.executed is True
    filters = q.body["query"]["bool"]["filter"]
    assert {"term": {"PortType": "edge"}} in filters and {"term": {"PortState": "LinkDown"}} in filters
    assert {"range": {"EventTimestamp": {"gte": START, "lte": END}}} in filters
    assert q.body["sort"] == [{"EventTimestamp": {"order": "asc"}}]
    assert "@timestamp" not in json.dumps(q.body["query"]) + json.dumps(q.body["sort"])
    assert "cluster" not in json.dumps(q.body)           # scope is metadata, never a query field
    assert q.dataset == DS and q.as_dict()["cluster"] == "training-cluster"


def test_physical_field_names_follow_the_mapping():
    a = adapter([event()], style="text_keyword")
    r = fetch_events(a, req(port="x1000c1r3j100p0", neighbor="x1000c1s0b0n1h0"))
    filters = r.execution.query.body["query"]["bool"]["filter"]
    assert {"term": {"PortState.keyword": "LinkDown"}} in filters
    assert {"term": {"Port.keyword": "x1000c1r3j100p0"}} in filters
    assert {"term": {"Neighbor.keyword": "x1000c1s0b0n1h0"}} in filters
    assert {"range": {"EventTimestamp": {"gte": START, "lte": END}}} in filters
    assert r.ok and len(r.events) == 1


def test_window_longer_than_registered_cap_is_rejected_not_shortened():
    fields = resolve_physical_fields(SLINGSHOT_PORTSTATE, ENTRY, portstate_mapping(), exact=("PortType", "PortState", "Port", "Neighbor"),
                                     dates=("EventTimestamp",))
    with pytest.raises(EventQueryError, match="7d"):
        build_event_query(req(start="2026-07-01T00:00:00Z", end="2026-07-21T00:00:00Z"), fields, ENTRY)
    r = fetch_events(adapter(), req(start="2026-07-01T00:00:00Z", end="2026-07-21T00:00:00Z"))
    assert r.failure.code == "invalid_event_request"


@pytest.mark.parametrize("kw", [dict(start="2026-07-21T19:00:00Z", end=START), dict(port=""), dict(neighbor=5),
                                dict(max_events=1), dict(max_events=True)])
def test_invalid_event_requests(kw):
    with pytest.raises(EventQueryError):
        req(**kw)
    with pytest.raises(Exception):
        EventRequest.create(DS, "2026-07-21T18:00:00", END)


# ---- execution ---------------------------------------------------------------------

def test_successful_execution_carries_existing_result_conventions_and_source_identifiers():
    r = fetch_events(adapter([event("doc-1")]), req())
    assert r.ok and r.events[0].source_id == "doc-1" and r.events[0].source_index == "slingshot_portstate"
    b = r.execution.block
    assert b["execution_status"] == "success" and b["endpoint"] == "local://in-memory"
    assert b["resolved_time_range"] == {"start": START, "end": END} and b["fetched_at"].endswith("Z")
    assert b["metadata"]["shards"]["failed"] == 0 and b["metadata"]["count"]["value"] == 1
    assert r.physical_fields.exact("PortState") == "PortState"


def test_non_edge_and_wrong_state_events_are_excluded():
    docs = [event("a", PortType="fabric"), event("b", PortState="LinkUp"), event("c")]
    r = fetch_events(adapter(docs), req())
    assert [e.source_id for e in r.events] == ["c"]


def test_python_recheck_drops_documents_the_source_should_not_have_returned():
    a = adapter()
    bad = [{"_index": "slingshot_portstate", "_id": "x1", "_source": {**EVENT, "PortType": "fabric"}},
           {"_index": "slingshot_portstate", "_id": "x2", "_source": {**EVENT, "PortState": "LinkUp"}},
           {"_index": "slingshot_portstate", "_id": "x3", "_source": {**EVENT, "EventTimestamp": "2026-07-21T20:00:00Z"}},
           {"_index": "slingshot_portstate", "_id": "x4", "_source": {**EVENT, "Port": "other"}},
           {"_index": "slingshot_portstate", "_id": "x5", "_source": EVENT}]
    a.raw_override = {"took": 1, "timed_out": False, "_shards": {"total": 1, "successful": 1, "failed": 0},
                      "hits": {"total": {"value": 5, "relation": "eq"}, "hits": bad}}
    r = fetch_events(a, req(port=EVENT["Port"]))
    assert [e.source_id for e in r.events] == ["x5"]
    assert dict((i, why) for why, i in r.excluded) == {"x1": "not_edge_linkdown", "x2": "not_edge_linkdown",
                                                        "x3": "outside_window", "x4": "port_mismatch"}


def test_event_time_is_EventTimestamp_not_ingest_timestamp():
    inside_by_ingest_only = event("late", EventTimestamp="2026-07-21T17:00:00Z", **{"@timestamp": "2026-07-21T18:30:00Z"})
    inside_by_event_time = event("ok", EventTimestamp="2026-07-21T18:30:00Z", **{"@timestamp": "2026-07-21T20:00:00Z"})
    r = fetch_events(adapter([inside_by_ingest_only, inside_by_event_time]), req())
    assert [e.source_id for e in r.events] == ["ok"]
    assert r.events[0].event_timestamp.isoformat().startswith("2026-07-21T18:30:00")
    assert r.events[0].ingest_timestamp.hour == 20


def test_window_boundaries_are_inclusive():
    docs = [event("s", EventTimestamp=START), event("e", EventTimestamp=END),
            event("before", EventTimestamp="2026-07-21T17:59:59Z"), event("after", EventTimestamp="2026-07-21T19:00:01Z")]
    assert sorted(e.source_id for e in fetch_events(adapter(docs), req()).events) == ["e", "s"]


def test_no_matching_event_is_a_successful_empty_result_not_a_failure():
    r = fetch_events(adapter([event(PortState="LinkUp")]), req())
    assert r.ok and r.events == () and r.execution.status == "empty_result"
    sel = select_event(r.events)
    assert sel.status is EventSelectionStatus.NO_EVENT and sel.event is None


def test_missing_required_field_is_a_stage_failure_not_a_dropped_row():
    bad = {k: v for k, v in EVENT.items() if k != "Neighbor"}
    r = fetch_events(adapter([("slingshot_portstate", "m1", bad), event("ok")]), req())
    assert not r.ok and r.failure.stage == "event_query" and r.failure.code == "invalid_source_record"
    assert "Neighbor" in r.failure.message and r.events == ()


def test_source_failures_are_failures_and_the_query_is_marked_executed():
    for status, code in (("timeout", "timeout"), ("endpoint_unreachable", "endpoint_unreachable"),
                         ("endpoint_error", "endpoint_error")):
        a = adapter([event()])
        a.override = opensearch_client.ExecutionOutcome(status=status, error="boom user=alice")
        r = fetch_events(a, req())
        assert not r.ok and r.failure.code == code and r.execution.query.executed is True
        assert r.execution.block["execution_status"] == status


def test_incomplete_or_malformed_responses_are_failures():
    a = adapter()
    a.raw_override = {"timed_out": True, "_shards": {"total": 1, "successful": 1, "failed": 0}, "hits": {"total": {"value": 0}, "hits": []}}
    r = fetch_events(a, req())
    assert not r.ok and r.failure.code == "partial" and "timed_out" in r.failure.message
    a.raw_override = {"_shards": {"total": 2, "successful": 1, "failed": 1}, "hits": {"total": {"value": 0}, "hits": []}}
    assert fetch_events(a, req()).failure.code == "partial"
    a.raw_override = {"_shards": {"total": 1, "successful": 0, "failed": 1}, "hits": {"hits": []}}
    assert fetch_events(a, req()).failure.code == "endpoint_error"
    a.raw_override = {"_shards": {"total": 1, "successful": 1, "failed": 0}, "hits": {"total": {"value": 1}, "hits": ["junk"]}}
    assert fetch_events(a, req()).failure.code == "endpoint_error"


def test_adapter_exception_is_a_failure_not_a_crash():
    class Boom(LocalSearchAdapter):
        def search(self, index_pattern, body):
            raise RuntimeError("socket closed")
    a = Boom(mappings={"slingshot_portstate": portstate_mapping()})
    r = fetch_events(a, req())
    assert not r.ok and r.failure.code == "endpoint_error" and r.execution.query.executed is True


def test_mapping_failures_stop_before_any_query_is_generated_or_sent():
    a = LocalSearchAdapter([event()])                       # no mapping available
    r = fetch_events(a, req())
    assert r.failure.code == "mapping_unavailable" and a.searches == [] and r.execution is None
    a2 = adapter([event()], style="text_only")
    r2 = fetch_events(a2, req())
    assert r2.failure.code == "field_mapping_unresolved" and a2.searches == []


def test_a_query_is_not_marked_executed_when_it_was_never_sent():
    a = adapter()
    wrong_index = GeneratedQuery("event_query", PORTSTATE_PATTERN_ID, "*", {"size": 1}, DS, "x")
    ex = run_search(a, ENTRY, wrong_index)
    assert ex.status == "not_executed" and ex.query.executed is False and a.searches == []
    bad_body = GeneratedQuery("event_query", PORTSTATE_PATTERN_ID, ENTRY.index_pattern,
                              {"size": 1, "_source": ["Port"], "query": {"match_all": {}}}, DS, "x")
    ex2 = run_search(a, ENTRY, bad_body)
    assert ex2.status == "not_executed" and ex2.query.executed is False and a.searches == []


@pytest.mark.parametrize("body,fragment", [
    ({"size": 1, "_source": ["a"], "query": {"bool": {"filter": [{"term": {"a": 1}}]}}, "script_fields": {}}, "unexpected"),
    ({"size": 0, "_source": ["a"], "query": {"bool": {"filter": [{"term": {"a": 1}}]}}}, "size"),
    ({"size": 10_000, "_source": ["a"], "query": {"bool": {"filter": [{"term": {"a": 1}}]}}}, "size"),
    ({"size": 1, "query": {"bool": {"filter": [{"term": {"a": 1}}]}}}, "_source"),
    ({"size": 1, "_source": ["a"], "query": {"bool": {"filter": [{"wildcard": {"a": "*"}}]}}}, "term or range"),
    ({"size": 1, "_source": ["a"], "query": {"bool": {"filter": []}}}, "filter"),
    ({"size": 1, "_source": ["a"], "query": {"bool": {"filter": [{"term": {"a": 1}}], "should": []}}}, "filter"),
])
def test_body_check_rejects_anything_outside_the_template(body, fragment):
    assert fragment in check_body(body, ENTRY)


def test_empty_matching_hits_with_total_zero_stays_empty_result():
    a = adapter()
    a.raw_override = {"_shards": {"total": 1, "successful": 1, "failed": 0}, "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []}}
    r = fetch_events(a, req())
    assert r.ok and r.execution.status in ("success", "empty_result")
    assert r.events == ()


def test_client_port_uses_the_existing_opensearch_client(monkeypatch, settings):
    calls = {}

    def fake_search(base_url, index_pattern, body, timeout, auth):
        calls["search"] = (base_url, index_pattern, body, timeout, auth)
        return opensearch_client.ExecutionOutcome(status="empty_result", raw_body={
            "_shards": {"total": 1, "successful": 1, "failed": 0}, "hits": {"total": {"value": 0}, "hits": []}})

    def fake_mapping(base_url, index_pattern, timeout, auth):
        calls["mapping"] = (base_url, index_pattern)
        return portstate_mapping()

    monkeypatch.setattr(opensearch_client, "search", fake_search)
    monkeypatch.setattr(opensearch_client, "get_field_mapping", fake_mapping)
    port = ClientSearchPort(settings)
    r = fetch_events(port, req())
    assert r.ok and r.events == ()
    assert calls["search"][0] == settings.opensearch_url and calls["search"][1] == "slingshot_portstate"
    assert calls["mapping"] == (settings.opensearch_url, "slingshot_portstate")
    assert r.execution.block["endpoint"] == settings.opensearch_url


def test_errors_are_redacted_through_the_existing_policy():
    a = adapter()
    a.override = opensearch_client.ExecutionOutcome(status="endpoint_error", error="denied for user alice@example.com")
    r = fetch_events(a, req())
    assert "alice@example.com" not in r.failure.message


# ---- selection ---------------------------------------------------------------------

def sel(*docs, **kw):
    events = [SlingshotEvent.from_source(d[2], DS, source_index=d[0], source_id=d[1]) for d in docs]
    return select_event(events, **kw)


def test_one_event_is_selected():
    s = sel(event("a"))
    assert s.status is EventSelectionStatus.SELECTED and s.event.source_id == "a"


def test_multiple_events_ask_for_clarification_and_never_pick_the_latest():
    s = sel(event("a"), event("b", EventTimestamp="2026-07-21T18:40:00Z", Port="x1000c1r3j101p0"))
    assert s.status is EventSelectionStatus.NEEDS_CLARIFICATION and s.event is None
    assert len(s.candidates) == 2 and "Which event" in s.message
    assert "x1000c1r3j100p0" in s.message and "x1000c1r3j101p0" in s.message


def test_naming_the_port_narrows_to_one_event():
    docs = [event("a"), event("b", Port="x1000c1r3j101p0")]
    r = fetch_events(adapter(docs), req(port="x1000c1r3j101p0"))
    assert select_event(r.events).event.source_id == "b"
    assert select_event(fetch_events(adapter(docs), req()).events).status is EventSelectionStatus.NEEDS_CLARIFICATION


def test_identical_documents_are_one_event_and_kept_as_evidence():
    s = sel(event("a"), event("b"))
    assert s.status is EventSelectionStatus.SELECTED and s.event.source_id == "a"
    assert [d.source_id for d in s.duplicates] == ["b"]


def test_truncated_results_cannot_be_treated_as_one_event():
    docs = [event(f"d{i}", Port=f"x1000c1r3j10{i}p0") for i in range(3)]
    r = fetch_events(adapter(docs), EventRequest.create(DS, START, END, max_events=2))
    assert r.ok and r.truncated and len(r.events) == 2
    assert select_event(r.events, truncated=r.truncated).status is EventSelectionStatus.NEEDS_CLARIFICATION
    only = fetch_events(adapter([event("a")]), req())
    assert select_event(only.events, truncated=True).status is EventSelectionStatus.NEEDS_CLARIFICATION
    assert "More matching documents" in select_event(only.events, truncated=True).message


def test_many_candidates_are_summarised():
    docs = [event(f"d{i}", Port=f"p{i:02d}") for i in range(12)]
    s = sel(*docs)
    assert "and 2 more" in s.message and len(s.candidates) == 12


def test_dataset_scope_is_enforced_on_events():
    other = DatasetContext("other-cluster")
    with pytest.raises(DatasetScopeError):
        SlingshotEvent.from_source(EVENT, DS, record_scope=other)
    r = fetch_events(adapter([event()]), EventRequest.create(other, START, END))
    assert r.events[0].dataset == other and r.execution.query.dataset == other


def test_selection_as_dict_keeps_source_metadata():
    d = sel(event("a")).as_dict()
    assert d["status"] == "selected" and d["event"]["source"] == {"index": "slingshot_portstate", "id": "a"}
    assert d["event"]["EventTimestamp"] == "2026-07-21T18:15:00Z" and d["event"]["Neighbor"] == "x1000c1s0b0n1h0"
