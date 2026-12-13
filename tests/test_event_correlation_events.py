"""Batch 2: registry, physical fields, the event query skill, execution and event selection."""
import copy
import json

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
from app.event_correlation.search import ClientSearchPort, GeneratedQuery, check_body, run_search, _validate_response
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


def test_legacy_view_uses_shared_entries_and_refuses_unknown_patterns():
    shared = load_registry(DEFAULT_REGISTRY_PATH)
    assert shared.get(PORTSTATE_PATTERN_ID) == require_pattern(REG, PORTSTATE_PATTERN_ID)
    assert shared.get(JOBS_PATTERN_ID) == require_pattern(REG, JOBS_PATTERN_ID)
    with pytest.raises(RegistryError):
        require_pattern(REG, "unregistered_family")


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


def test_empty_matching_hits_with_total_zero_stays_empty_result():
    a = adapter()
    a.raw_override = {"_shards": {"total": 1, "successful": 1, "failed": 0}, "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []}}
    r = fetch_events(a, req())
    assert r.ok and r.execution.status in ("success", "empty_result")
    assert r.events == ()


def test_client_port_uses_the_existing_opensearch_client(monkeypatch, settings):
    calls = {}

    def fake_search(base_url, index_pattern, body, timeout, auth, *, filter_response):
        assert filter_response is False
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


# ---- correction 1: truncation is checked before "no event" -----------------------------

def test_truncated_result_with_no_candidates_is_incomplete_never_no_event():
    s = select_event([], truncated=True)
    assert s.status is EventSelectionStatus.INCOMPLETE and s.event is None and s.candidates == ()
    assert "cannot be concluded" in s.message
    assert select_event([], truncated=False).status is EventSelectionStatus.NO_EVENT


def test_a_full_page_the_python_recheck_rejects_is_incomplete_not_no_event():
    a = adapter()
    junk = [{"_index": "slingshot_portstate", "_id": f"j{i}", "_source": {**EVENT, "PortState": "LinkUp"}}
            for i in range(2)]
    a.raw_override = {"_shards": {"total": 1, "successful": 1, "failed": 0},
                      "hits": {"total": {"value": 9, "relation": "eq"}, "hits": junk}}
    r = fetch_events(a, EventRequest.create(DS, START, END, max_events=2))
    assert r.ok and r.events == () and r.truncated
    assert select_event(r.events, truncated=r.truncated).status is EventSelectionStatus.INCOMPLETE


# ---- correction 2: mapping-retrieval exceptions -------------------------------------------

class RaisingMapping(LocalSearchAdapter):
    def get_mapping(self, index_pattern):
        self.mapping_requests.append(index_pattern)
        raise ConnectionError("cluster refused connection for user bob@example.com")


def test_mapping_fetch_exception_is_a_typed_failure_and_no_search_is_sent():
    a = RaisingMapping([event()])
    r = fetch_events(a, req())
    assert not r.ok and r.failure.stage == "event_query" and r.failure.code == "mapping_unavailable"
    assert a.searches == [] and r.execution is None and a.mapping_requests == ["slingshot_portstate"]
    assert "bob@example.com" not in r.failure.message          # redacted like other diagnostics


# ---- correction 3: malformed vs valid empty responses --------------------------------------

OK_SHARDS = {"total": 1, "successful": 1, "failed": 0}


def run_raw(raw):
    a = adapter()
    a.raw_override = raw
    return fetch_events(a, req())


@pytest.mark.parametrize("raw", [
    {"_shards": OK_SHARDS},                                                          # no hits object
    {"_shards": OK_SHARDS, "hits": []},                                              # hits not an object
    {"_shards": OK_SHARDS, "hits": {}},                                              # no hits.hits, no total
    {"_shards": OK_SHARDS, "hits": {"total": {"value": 3, "relation": "eq"}}},       # rows missing but total > 0
    {"_shards": OK_SHARDS, "hits": {"total": {"value": 0, "relation": "gte"}}},      # zero but not exact
    {"_shards": OK_SHARDS, "hits": {"total": {"value": 0, "relation": "eq"}, "hits": {}}},   # hits.hits not a list
    {"_shards": OK_SHARDS, "hits": {"total": {"value": 0}, "hits": None}},           # null array is not an array
    {"hits": {"total": {"value": 0, "relation": "eq"}, "hits": []}},                 # no _shards
    {"_shards": OK_SHARDS, "hits": {"total": {"value": -1}, "hits": []}},            # invalid total
    {"_shards": OK_SHARDS, "hits": {"total": {"value": "0"}, "hits": []}},           # non-numeric total
    {"_shards": OK_SHARDS, "hits": {"total": {"value": 0, "relation": "weird"}, "hits": []}},
    {"_shards": OK_SHARDS, "hits": {"total": {"value": 0, "relation": "eq"},
                                    "hits": [{"_id": "a", "_source": EVENT}]}},       # total smaller than rows
    {"_shards": OK_SHARDS, "hits": {"total": {"value": 1, "relation": "eq"}, "hits": [{"_id": 7, "_source": EVENT}]}},
    {"_shards": OK_SHARDS, "hits": {"total": {"value": 1, "relation": "eq"}, "hits": [{"_id": "a"}]}},
    {"_shards": OK_SHARDS, "timed_out": "no", "hits": {"total": {"value": 0}, "hits": []}},
    {"_shards": OK_SHARDS, "hits": {"hits": []}},                                    # empty array but no total
    {"_shards": OK_SHARDS, "hits": {"total": None, "hits": []}},                     # null total
    {"_shards": OK_SHARDS, "hits": {"hits": [{"_id": "a", "_source": EVENT}]}},      # rows but no total
    {"_shards": OK_SHARDS, "hits": {"total": 0, "hits": [{"_id": "a", "_source": EVENT}]}},   # scalar total < rows
    {"_shards": OK_SHARDS, "hits": {"total": 1, "hits": [{"_id": "a", "_source": EVENT},
                                                         {"_id": "b", "_source": EVENT}]}},
    "not an object",
])
def test_malformed_responses_are_endpoint_errors_not_empty_results(raw):
    r = run_raw(raw)
    assert not r.ok and r.failure.code == "endpoint_error" and "malformed" in r.failure.message
    assert r.execution.query.executed is True and r.events == ()


@pytest.mark.parametrize("raw", [
    {"_shards": OK_SHARDS, "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []}},
    {"_shards": OK_SHARDS, "hits": {"total": {"value": 0}, "hits": []}},
    {"_shards": OK_SHARDS, "hits": {"total": 0, "hits": []}},
])
def test_valid_empty_responses_stay_empty_results(raw):
    r = run_raw(raw)
    assert r.ok and r.events == () and r.execution.status == "empty_result" and not r.truncated


def test_validate_response_directly():
    assert _validate_response({"_shards": OK_SHARDS, "hits": {"total": {"value": 0}, "hits": []}}) is None
    assert "hits" in _validate_response({"_shards": OK_SHARDS})


# ---- correction 4: a non-exact total relation is incomplete ---------------------------------

def test_gte_relation_is_incomplete_even_when_total_equals_returned_rows():
    a = adapter()
    a.raw_override = {"_shards": OK_SHARDS, "hits": {"total": {"value": 1, "relation": "gte"},
                                                     "hits": [{"_index": "slingshot_portstate", "_id": "a", "_source": EVENT}]}}
    r = fetch_events(a, req())
    assert r.ok and r.truncated and r.execution.truncated and r.execution.total_relation == "gte"
    assert r.execution.block["metadata"]["count"] == {"value": 1, "relation": "gte", "exact": False}
    assert select_event(r.events, truncated=r.truncated).status is EventSelectionStatus.NEEDS_CLARIFICATION


def test_gte_relation_with_zero_rows_is_incomplete_not_no_event():
    a = adapter()
    a.raw_override = {"_shards": OK_SHARDS, "hits": {"total": {"value": 0, "relation": "gte"}, "hits": []}}
    r = fetch_events(a, req())
    assert r.ok and r.truncated and r.events == ()
    assert select_event(r.events, truncated=r.truncated).status is EventSelectionStatus.INCOMPLETE


def test_eq_relation_with_matching_total_is_complete():
    r = fetch_events(adapter([event()]), req())
    assert r.execution.total_relation == "eq" and not r.truncated


# ---- correction 5: check_body enforces the closed template ----------------------------------

def valid_event_body():
    a = adapter([event()])
    r = fetch_events(a, req(port="x1000c1r3j100p0"))
    return copy.deepcopy(r.execution.query.body), r.physical_fields


def mutated(fn):
    body, fields = valid_event_body()
    fn(body)
    return check_body(body, ENTRY, fields=fields)


def test_generated_event_and_job_bodies_pass_the_strict_check():
    body, fields = valid_event_body()
    assert check_body(body, ENTRY, fields=fields) is None
    assert check_body(body, ENTRY) is None          # registry-only mode accepts it too
    for style in ("keyword", "text_keyword"):
        r = fetch_events(adapter([event()], style=style), req())
        assert check_body(r.execution.query.body, ENTRY, fields=r.physical_fields) is None


@pytest.mark.parametrize("name,fn,fragment", [
    ("extra top key", lambda b: b.update(script_fields={}), "template keys"),
    ("missing sort", lambda b: b.pop("sort"), "template keys"),
    ("missing track_total_hits", lambda b: b.pop("track_total_hits"), "template keys"),
    ("track_total_hits false", lambda b: b.update(track_total_hits=False), "track_total_hits"),
    ("track_total_hits int", lambda b: b.update(track_total_hits=1000), "track_total_hits"),
    ("size zero", lambda b: b.update(size=0), "size"),
    ("size huge", lambda b: b.update(size=10_000), "size"),
    ("size bool", lambda b: b.update(size=True), "size"),
    ("source subset", lambda b: b.update(_source=b["_source"][:-1]), "_source"),
    ("source superset", lambda b: b.update(_source=b["_source"] + ["Secret"]), "_source"),
    ("source repeated", lambda b: b["_source"].append(b["_source"][0]), "_source"),
    ("source true", lambda b: b.update(_source=True), "_source"),
    ("sort on keyword field", lambda b: b.update(sort=[{"Port": {"order": "asc"}}]), "sort field"),
    ("sort on ingest time", lambda b: b.update(sort=[{"@timestamp": {"order": "asc"}}]), "sort field"),
    ("sort on unknown field", lambda b: b.update(sort=[{"nope": {"order": "asc"}}]), "sort field"),
    ("sort two keys", lambda b: b.update(sort=[{"EventTimestamp": {"order": "asc"}}, {"Port": {"order": "asc"}}]), "single"),
    ("sort bad order", lambda b: b.update(sort=[{"EventTimestamp": {"order": "sideways"}}]), "order"),
    ("sort extra option", lambda b: b.update(sort=[{"EventTimestamp": {"order": "asc", "missing": "_first"}}]), "order"),
    ("sort script", lambda b: b.update(sort=[{"_script": {"order": "asc"}}]), "sort field"),
    ("query not bool", lambda b: b.update(query={"match_all": {}}), "bool"),
    ("bool with must", lambda b: b["query"]["bool"].update(must=[]), "bool"),
    ("bool with should", lambda b: b["query"]["bool"].update(should=[]), "bool"),
    ("empty filter", lambda b: b["query"]["bool"].update(filter=[]), "filter"),
    ("filter not list", lambda b: b["query"]["bool"].update(filter={"term": {}}), "filter"),
    ("too many filters", lambda b: b["query"]["bool"].update(filter=b["query"]["bool"]["filter"] * 5), "filter"),
    ("nested bool in filter", lambda b: b["query"]["bool"]["filter"].append({"bool": {"filter": []}}), "term or range"),
    ("wildcard leaf", lambda b: b["query"]["bool"]["filter"].append({"wildcard": {"Port": "*"}}), "term or range"),
    ("clause two leaves", lambda b: b["query"]["bool"]["filter"].append(
        {"term": {"Port": "x"}, "range": {"EventTimestamp": {"gte": "2026-07-21T18:00:00Z"}}}), "exactly one leaf"),
    ("term two fields", lambda b: b["query"]["bool"]["filter"].append({"term": {"Port": "x", "PortType": "edge"}}), "one field"),
    ("term on unapproved field", lambda b: b["query"]["bool"]["filter"].append({"term": {"Secret": "x"}}), "approved exact-match"),
    ("term on switch (not resolved)", lambda b: b["query"]["bool"]["filter"].append({"term": {"Switch": "x"}}), "approved exact-match"),
    ("term on ingest time", lambda b: b["query"]["bool"]["filter"].append({"term": {"@timestamp": "x"}}), "approved exact-match"),
    ("term on date field", lambda b: b["query"]["bool"]["filter"].append({"term": {"EventTimestamp": "x"}}), "approved exact-match"),
    ("term value dict", lambda b: b["query"]["bool"]["filter"].append({"term": {"Port": {"value": "x"}}}), "non-empty string"),
    ("term value int", lambda b: b["query"]["bool"]["filter"].append({"term": {"Port": 5}}), "non-empty string"),
    ("term value list", lambda b: b["query"]["bool"]["filter"].append({"term": {"Port": ["a"]}}), "non-empty string"),
    ("term value empty", lambda b: b["query"]["bool"]["filter"].append({"term": {"Port": " "}}), "non-empty string"),
    ("term with keyword suffix not resolved", lambda b: b["query"]["bool"]["filter"].append({"term": {"Port.keyword": "x"}}), "approved exact-match"),
    ("range on keyword field", lambda b: b["query"]["bool"]["filter"].append({"range": {"Port": {"gte": "2026-07-21T18:00:00Z"}}}), "approved date"),
    ("range on ingest time", lambda b: b["query"]["bool"]["filter"].append({"range": {"@timestamp": {"gte": "2026-07-21T18:00:00Z"}}}), "approved date"),
    ("range format option", lambda b: b["query"]["bool"]["filter"].append({"range": {"EventTimestamp": {"gte": "2026-07-21T18:00:00Z", "format": "epoch_millis"}}}), "may only use"),
    ("range time_zone option", lambda b: b["query"]["bool"]["filter"].append({"range": {"EventTimestamp": {"gte": "2026-07-21T18:00:00Z", "time_zone": "+05:30"}}}), "may only use"),
    ("range empty", lambda b: b["query"]["bool"]["filter"].append({"range": {"EventTimestamp": {}}}), "may only use"),
    ("range bound date math", lambda b: b["query"]["bool"]["filter"].append({"range": {"EventTimestamp": {"gte": "now-7d"}}}), "UTC timestamp"),
    ("range bound naive", lambda b: b["query"]["bool"]["filter"].append({"range": {"EventTimestamp": {"gte": "2026-07-21T18:00:00"}}}), "UTC timestamp"),
    ("range bound non-UTC", lambda b: b["query"]["bool"]["filter"].append({"range": {"EventTimestamp": {"gte": "2026-07-21T18:00:00+05:30"}}}), "UTC timestamp"),
    ("range bound number", lambda b: b["query"]["bool"]["filter"].append({"range": {"EventTimestamp": {"gte": 1}}}), "UTC timestamp"),
])
def test_check_body_rejects_everything_outside_the_template(name, fn, fragment):
    problem = mutated(fn)
    assert problem is not None and fragment in problem, (name, problem)


def test_check_body_rejects_non_object_and_wrong_type_nodes():
    body, fields = valid_event_body()
    assert "object" in check_body([], ENTRY, fields=fields)
    body["query"]["bool"]["filter"].append("term")
    assert "exactly one leaf" in check_body(body, ENTRY, fields=fields)


def test_resolved_paths_are_enforced_for_text_keyword_mappings():
    r = fetch_events(adapter([event()], style="text_keyword"), req())
    body, fields = copy.deepcopy(r.execution.query.body), r.physical_fields
    assert check_body(body, ENTRY, fields=fields) is None
    body["query"]["bool"]["filter"].append({"term": {"Port": "x"}})        # raw text field, not the keyword path
    assert "approved exact-match" in check_body(body, ENTRY, fields=fields)


def test_tampered_body_is_never_sent_and_never_marked_executed():
    a = adapter([event()])
    r0 = fetch_events(a, req())
    q = r0.execution.query
    body = copy.deepcopy(q.body)
    body["query"]["bool"]["filter"].append({"term": {"Secret": "x"}})
    a2 = adapter()
    ex = run_search(a2, ENTRY, GeneratedQuery(q.stage, q.pattern_id, q.index_pattern, body, DS, "tampered"),
                    fields=r0.physical_fields)
    assert ex.status == "not_executed" and ex.query.executed is False and a2.searches == []
    assert "approved exact-match" in ex.error


# ---- review: total is required, and scalar totals are exact -----------------------------------

def test_missing_total_is_malformed_even_with_an_empty_array():
    for raw in ({"_shards": OK_SHARDS, "hits": {"hits": []}},
                {"_shards": OK_SHARDS, "hits": {"total": None, "hits": []}}):
        problem = _validate_response(raw)
        assert problem and "hits.total" in problem
        r = run_raw(raw)
        assert not r.ok and r.failure.code == "endpoint_error" and r.events == ()


def test_scalar_total_is_exact_and_must_cover_the_returned_rows():
    row = {"_index": "slingshot_portstate", "_id": "a", "_source": EVENT}
    assert "smaller" in _validate_response({"_shards": OK_SHARDS, "hits": {"total": 0, "hits": [row]}})
    assert "smaller" in _validate_response({"_shards": OK_SHARDS, "hits": {"total": 1, "hits": [row, {**row, "_id": "b"}]}})
    assert _validate_response({"_shards": OK_SHARDS, "hits": {"total": 1, "hits": [row]}}) is None
    r = run_raw({"_shards": OK_SHARDS, "hits": {"total": 1, "hits": [row]}})
    assert r.ok and len(r.events) == 1 and not r.truncated and r.execution.total_relation == "eq"


def test_scalar_total_larger_than_rows_is_truncated():
    row = {"_index": "slingshot_portstate", "_id": "a", "_source": EVENT}
    r = run_raw({"_shards": OK_SHARDS, "hits": {"total": 3, "hits": [row]}})
    assert r.ok and r.truncated


def test_trimmed_array_is_valid_only_with_an_exact_zero_total():
    assert _validate_response({"_shards": OK_SHARDS, "hits": {"total": {"value": 0, "relation": "eq"}}}) is not None
    assert _validate_response({"_shards": OK_SHARDS, "hits": {"total": {"value": 0}}}) is not None
    assert _validate_response({"_shards": OK_SHARDS, "hits": {"total": 0}}) is not None
    assert _validate_response({"_shards": OK_SHARDS, "hits": {}}) is not None
    assert _validate_response({"_shards": OK_SHARDS, "hits": {"total": {"value": 0, "relation": "gte"}}}) is not None
    assert _validate_response({"_shards": OK_SHARDS, "hits": {"total": 2}}) is not None
