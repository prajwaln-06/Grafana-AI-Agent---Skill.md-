"""Batch 3: job query, deterministic overlap, deduplication and failure handling."""
import json

import pytest

from app import opensearch_client
from app.event_correlation import DatasetContext, DatasetScopeError, SlingshotEvent, SlurmJob, TopologyStatus
from app.event_correlation.job_query import build_job_query, deduplicate_jobs, evaluate_jobs, fetch_jobs
from app.event_correlation.rules import half_open_comparison
from app.event_correlation.registry import JOBS_PATTERN_ID, get_event_registry, require_pattern
from tests.event_correlation_fixtures import (
    LocalSearchAdapter,
    DS, EVENT, JOB, JOBS_INDEX, adapter, job, jobs_mapping, mapping_obj, resolution,
)

EV = SlingshotEvent.from_source(EVENT, DS, source_index="slingshot_portstate", source_id="e1")
T = EV.event_timestamp
MAP = mapping_obj()
ENTRY = require_pattern(get_event_registry(), JOBS_PATTERN_ID)


def J(i="j1", **over):
    return SlurmJob.from_source({**JOB, **over}, DS, source_index=JOBS_INDEX, source_id=i)


def fetch(docs=(), res=None, style="keyword", **kw):
    a = adapter(docs, style=style)
    return a, fetch_jobs(a, DS, EV, res or resolution(), **kw)


# ---- registry / query generation ----------------------------------------------------

def test_jobs_family_is_registered_with_documented_fields():
    assert ENTRY.index_pattern == "slurm_jobs-*" and ENTRY.enabled
    assert "@timestamp" not in ENTRY.queryable_fields and "@timestamp" in ENTRY.display_time_fields


def test_job_query_filters_server_geoname_and_interval():
    a, r = fetch([job()])
    q = r.execution.query
    assert q.index_pattern == "slurm_jobs-*" and q.executed is True
    f = q.body["query"]["bool"]["filter"]
    assert {"term": {"server_name": "training-wlm"}} in f
    assert {"term": {"geoname": "x1000c1s0b0n1"}} in f
    assert {"range": {"start_time": {"lte": "2026-07-21T18:15:00Z"}}} in f
    assert {"range": {"end_time": {"gt": "2026-07-21T18:15:00Z"}}} in f
    assert "cluster" not in json.dumps(q.body)


def test_job_query_uses_physical_fields_from_the_mapping():
    a, r = fetch([job()], style="text_keyword")
    f = r.execution.query.body["query"]["bool"]["filter"]
    assert {"term": {"server_name.keyword": "training-wlm"}} in f and {"term": {"geoname.keyword": "x1000c1s0b0n1"}} in f
    assert {"range": {"start_time": {"lte": "2026-07-21T18:15:00Z"}}} in f
    assert r.ok and len(r.jobs) == 1


def test_job_query_scope_mismatch_between_mapping_and_dataset():
    from app.event_correlation.fields import resolve_physical_fields
    fields = resolve_physical_fields("slurm_jobs-*", ENTRY, jobs_mapping(), exact=("server_name", "geoname"),
                                     dates=("start_time", "end_time"))
    with pytest.raises(DatasetScopeError):
        build_job_query(DatasetContext("other"), MAP, T, fields, ENTRY)


# ---- overlap rule (deterministic Python) --------------------------------------------

def test_matching_job_is_potentially_affected_with_evidence():
    a, r = fetch([job("j1")])
    assert r.ok and len(r.jobs) == 1
    ev = r.jobs[0]
    d = ev.as_dict()
    assert d["assessment"] == "potentially_affected"
    assert d["identity"] == {"server_name": "training-wlm", "job_id": "38646"}
    assert d["job"]["start_time"] == "2026-07-21T18:11:36Z" and d["job"]["end_time"] == "2026-07-21T18:21:44Z"
    assert d["job"]["job_state"] == "COMPLETED" and d["job"]["exit_code"] == "0:0"
    assert d["matched_geoname"] == "x1000c1s0b0n1" and d["source"] == [{"index": JOBS_INDEX, "id": "j1", "geoname": "x1000c1s0b0n1"}]
    c = d["time_comparison"]
    assert c["rule"] == "start_time <= EventTimestamp < end_time" and c["satisfied"] and c["instant"] == "2026-07-21T18:15:00Z"
    assert c["lower_inclusive"] is True and c["upper_inclusive"] is False
    assert d["slurm_node_listed_in_nodes_assigned"] is True
    text = json.dumps(d).lower()
    assert "failed" not in text and "degrad" not in text and "root cause" not in text


@pytest.mark.parametrize("start,end,expected", [
    ("2026-07-21T18:15:01Z", "2026-07-21T18:30:00Z", False),   # event before job start
    ("2026-07-21T18:15:00Z", "2026-07-21T18:30:00Z", True),    # event at job start (inclusive)
    ("2026-07-21T18:00:00Z", "2026-07-21T18:30:00Z", True),    # inside
    ("2026-07-21T18:00:00Z", "2026-07-21T18:15:00Z", False),   # event at job end (exclusive)
    ("2026-07-21T18:00:00Z", "2026-07-21T18:14:59Z", False),   # event after job end
    ("2026-07-21T18:00:00Z", "2026-07-21T18:15:01Z", True),    # one second before end
])
def test_overlap_boundaries(start, end, expected):
    docs = [J("a", start_time=start, end_time=end)]
    assert bool(evaluate_jobs(docs, MAP, T).jobs) is expected
    _, r = fetch([job("a", start_time=start, end_time=end)])   # query + re-check agree
    assert bool(r.jobs) is expected


def test_exclusion_reasons_are_recorded():
    docs = [J("a", server_name="other-wlm"), J("b", geoname="x9"), J("c", start_time="2026-07-21T18:16:00Z"),
            J("d", end_time="2026-07-21T18:15:00Z", start_time="2026-07-21T18:00:00Z"), J("e", job_id="2")]
    ev = evaluate_jobs(docs, MAP, T)
    assert {x.source_id: x.reason for x in ev.exclusions} == {
        "a": "server_name_mismatch", "b": "geoname_mismatch", "c": "before_start", "d": "at_or_after_end"}
    assert [j.job.job_id for j in ev.jobs] == ["2"] and ev.documents_considered == 5


def test_server_and_geoname_must_both_match():
    _, r = fetch([job("a", server_name="other-wlm"), job("b", geoname="x1000c1s0b0n2")])
    assert r.ok and r.jobs == ()                         # query excludes them; empty is a valid result
    assert r.execution.status == "empty_result"


def test_python_enforces_filters_even_if_the_source_returns_extra_documents():
    a = adapter()
    docs = [{"_index": JOBS_INDEX, "_id": "x1", "_source": {**JOB, "server_name": "other-wlm"}},
            {"_index": JOBS_INDEX, "_id": "x2", "_source": {**JOB, "geoname": "other"}},
            {"_index": JOBS_INDEX, "_id": "x3", "_source": {**JOB, "end_time": "2026-07-21T18:15:00Z"}},
            {"_index": JOBS_INDEX, "_id": "x4", "_source": JOB}]
    a.raw_override = {"_shards": {"total": 1, "successful": 1, "failed": 0},
                      "hits": {"total": {"value": 4, "relation": "eq"}, "hits": docs}}
    r = fetch_jobs(a, DS, EV, resolution())
    assert r.ok and [j.documents[0].source_id for j in r.jobs] == ["x4"] and len(r.exclusions) == 3


# ---- deduplication ------------------------------------------------------------------

def test_duplicate_documents_for_one_job_collapse_and_keep_evidence():
    docs = [job("a"), job("b"), job("c", geoname="x1000c1s0b0n1")]
    _, r = fetch(docs)
    assert len(r.jobs) == 1
    ev = r.jobs[0]
    assert ev.duplicate_documents == 3 and [d.source_id for d in ev.documents] == ["a", "b", "c"]
    assert ev.matched_geoname == "x1000c1s0b0n1" and ev.inconsistent_fields == ()


def test_dedup_uses_server_name_and_job_id_never_job_id_alone():
    pairs = [(j, half_open_comparison("job interval", "r", j.start_time, T, j.end_time))
             for j in (J("a"), J("b", server_name="second-wlm"), J("c"), J("d", server_name="second-wlm", job_id="9"))]
    out = deduplicate_jobs(pairs, MAP)
    assert [(e.job.server_name, e.job.job_id, e.duplicate_documents) for e in out] == [
        ("second-wlm", "38646", 1), ("second-wlm", "9", 1), ("training-wlm", "38646", 2)]
    assert J("a").identity == ("training-wlm", "38646")


def test_same_job_id_on_another_server_is_not_this_servers_job():
    ev = evaluate_jobs([J("a"), J("b", server_name="second-wlm")], MAP, T)
    assert [j.job.server_name for j in ev.jobs] == ["training-wlm"] and len(ev.exclusions) == 1


def test_multiple_node_locations_only_the_mapped_location_matches():
    docs = [J("a"), J("b", geoname="x1000c1s0b0n2"), J("c", job_id="77", geoname="x1000c1s0b0n2")]
    ev = evaluate_jobs(docs, MAP, T)
    assert [(j.job.job_id, j.matched_geoname) for j in ev.jobs] == [("38646", "x1000c1s0b0n1")]
    assert {x.reason for x in ev.exclusions} == {"geoname_mismatch"} and len(ev.exclusions) == 2


def test_multiple_distinct_jobs_are_sorted_deterministically():
    docs = [J("a", job_id="200"), J("b", job_id="100"), J("c", job_id="100")]
    ev = evaluate_jobs(docs, MAP, T)
    assert [(j.job.job_id, j.duplicate_documents) for j in ev.jobs] == [("100", 2), ("200", 1)]
    assert [j.job.job_id for j in evaluate_jobs(list(reversed(docs)), MAP, T).jobs] == ["100", "200"]


def test_inconsistent_duplicates_are_reported_not_hidden():
    docs = [J("a"), J("b", job_state="FAILED", exit_code="1:0")]
    ev = evaluate_jobs(docs, MAP, T).jobs[0]
    assert set(ev.inconsistent_fields) == {"job_state", "exit_code"} and ev.duplicate_documents == 2
    assert [d.source_id for d in ev.documents] == ["a", "b"]


def test_outcome_fields_are_optional():
    doc = {k: v for k, v in JOB.items() if k not in ("job_state", "exit_code")}
    _, r = fetch([(JOBS_INDEX, "a", doc)])
    d = r.jobs[0].as_dict()["job"]
    assert d["job_state"] is None and d["exit_code"] is None


def test_slurm_node_listing_is_informational_only():
    doc = {**JOB, "nodes_assigned": ["nid999"]}
    _, r = fetch([(JOBS_INDEX, "a", doc)])
    assert len(r.jobs) == 1 and r.jobs[0].slurm_node_listed is False   # still matched by Rules 3-5
    doc2 = {k: v for k, v in JOB.items() if k != "nodes_assigned"}
    assert fetch([(JOBS_INDEX, "a", doc2)])[1].jobs[0].slurm_node_listed is None


# ---- invalid data and failures -------------------------------------------------------

@pytest.mark.parametrize("field", ["server_name", "job_id", "geoname", "start_time", "end_time"])
def test_missing_required_job_field_is_a_stage_failure(field):
    bad = {k: v for k, v in JOB.items() if k != field}
    a = adapter()
    a.raw_override = {"_shards": {"total": 1, "successful": 1, "failed": 0},
                      "hits": {"total": {"value": 2, "relation": "eq"},
                               "hits": [{"_index": JOBS_INDEX, "_id": "bad", "_source": bad},
                                        {"_index": JOBS_INDEX, "_id": "ok", "_source": JOB}]}}
    r = fetch_jobs(a, DS, EV, resolution())
    assert not r.ok and r.failure.stage == "job_query" and r.failure.code == "invalid_source_record"
    assert field in r.failure.message and r.jobs == ()


@pytest.mark.parametrize("over", [{"start_time": "2026-07-21 18:11:36"}, {"end_time": "garbage"},
                                  {"end_time": "2026-07-21T18:00:00Z"}, {"job_id": 38646}])
def test_invalid_timestamps_or_types_are_stage_failures(over):
    a = adapter()
    a.raw_override = {"_shards": {"total": 1, "successful": 1, "failed": 0},
                      "hits": {"total": {"value": 1, "relation": "eq"},
                               "hits": [{"_index": JOBS_INDEX, "_id": "x", "_source": {**JOB, **over}}]}}
    r = fetch_jobs(a, DS, EV, resolution())
    assert not r.ok and r.failure.code == "invalid_source_record"


def test_no_overlapping_job_is_a_successful_empty_result():
    _, r = fetch([job(start_time="2026-07-21T10:00:00Z", end_time="2026-07-21T11:00:00Z")])
    assert r.ok and r.jobs == () and r.failure is None and r.execution.block["execution_status"] == "empty_result"


def test_source_failures_fail_the_stage_and_query_is_marked_executed():
    for status in ("timeout", "endpoint_unreachable", "endpoint_error"):
        a = adapter([job()])
        a.override = opensearch_client.ExecutionOutcome(status=status, error="x")
        r = fetch_jobs(a, DS, EV, resolution())
        assert not r.ok and r.failure.code == status and r.failure.stage == "job_query"
        assert r.jobs == () and r.execution.query.executed is True


def test_partial_response_is_not_used():
    a = adapter([job()])
    a.raw_override = {"timed_out": True, "_shards": {"total": 2, "successful": 2, "failed": 0},
                      "hits": {"total": {"value": 1, "relation": "eq"},
                               "hits": [{"_index": JOBS_INDEX, "_id": "a", "_source": JOB}]}}
    r = fetch_jobs(a, DS, EV, resolution())
    assert not r.ok and r.failure.code == "partial" and r.jobs == ()


def test_more_matching_documents_than_returned_is_incomplete_not_partial_findings():
    docs = [job(f"d{i}", job_id=str(i)) for i in range(3)]
    a, r = fetch(docs, max_documents=2)
    assert not r.ok and r.failure.code == "incomplete_results" and r.jobs == ()
    assert "3" in r.failure.message and "2" in r.failure.message


def test_unresolved_topology_blocks_the_job_query_entirely():
    for status in (TopologyStatus.NO_MAPPING, TopologyStatus.AMBIGUOUS):
        a = adapter([job()])
        r = fetch_jobs(a, DS, EV, resolution(status=status))
        assert not r.ok and r.failure.code == "topology_not_resolved" and r.execution is None
        assert a.searches == [] and a.mapping_requests == []


def test_mapping_problems_stop_before_any_search():
    a = adapter([job()], style="text_only")
    r = fetch_jobs(a, DS, EV, resolution())
    assert r.failure.code == "field_mapping_unresolved" and a.searches == []
    from tests.event_correlation_fixtures import LocalSearchAdapter
    b = LocalSearchAdapter([job()])
    r2 = fetch_jobs(b, DS, EV, resolution())
    assert r2.failure.code == "mapping_unavailable" and b.searches == []


def test_dataset_scope_mismatch_raises():
    other = DatasetContext("other-cluster")
    with pytest.raises(DatasetScopeError):
        fetch_jobs(adapter([job()]), other, EV, resolution())
    with pytest.raises(DatasetScopeError):
        fetch_jobs(adapter([job()]), DS, EV, resolution(ds=other))


def test_execution_metadata_follows_existing_conventions():
    _, r = fetch([job("a")])
    b = r.execution.block
    assert b["execution_status"] == "success" and b["endpoint"] == "local://in-memory"
    assert b["resolved_time_range"] == {"instant": "2026-07-21T18:15:00Z"} and b["fetched_at"].endswith("Z")
    assert b["metadata"]["count"] == {"value": 1, "relation": "eq", "exact": True}
    assert r.execution.hits[0].index == JOBS_INDEX and r.execution.hits[0].id == "a"


def test_rows_are_projected_to_the_registered_fields_only():
    doc = {**JOB, "secret_extra": "do-not-return", "Resource": {"x": 1}}
    _, r = fetch([(JOBS_INDEX, "a", doc)])
    assert "secret_extra" not in r.execution.hits[0].source and "Resource" not in r.execution.hits[0].source


# ---- corrections for the job stage ---------------------------------------------------------

def test_job_mapping_fetch_exception_is_a_typed_failure_and_no_search_is_sent():
    class Raising(LocalSearchAdapter):
        def get_mapping(self, index_pattern):
            self.mapping_requests.append(index_pattern)
            raise TimeoutError("mapping timed out for carol@example.com")
    a = Raising([job()])
    r = fetch_jobs(a, DS, EV, resolution())
    assert not r.ok and r.failure.stage == "job_query" and r.failure.code == "timeout"
    assert a.searches == [] and r.execution is None and r.jobs == ()
    assert "carol@example.com" not in r.failure.message


@pytest.mark.parametrize("raw", [
    {"_shards": {"total": 1, "successful": 1, "failed": 0}},
    {"_shards": {"total": 1, "successful": 1, "failed": 0}, "hits": {}},
    {"_shards": {"total": 1, "successful": 1, "failed": 0}, "hits": {"total": {"value": 2, "relation": "eq"}}},
    {"_shards": {"total": 1, "successful": 1, "failed": 0}, "hits": {"hits": [{"_id": "a", "_source": JOB}]}, "timed_out": 1},
])
def test_malformed_job_responses_fail_the_stage_instead_of_meaning_no_jobs(raw):
    a = adapter([job()])
    a.raw_override = raw
    r = fetch_jobs(a, DS, EV, resolution())
    assert not r.ok and r.failure.code == "endpoint_error" and "malformed" in r.failure.message and r.jobs == ()


def test_zero_job_response_requires_a_valid_explicit_hit_array():
    a = adapter([job()])
    a.raw_override = {"_shards": {"total": 1, "successful": 1, "failed": 0},
                      "hits": {"total": {"value": 0, "relation": "eq"}}}
    r = fetch_jobs(a, DS, EV, resolution())
    assert not r.ok and r.jobs == () and r.execution.status == "endpoint_error"
    a.raw_override["hits"]["hits"] = []
    r = fetch_jobs(a, DS, EV, resolution())
    assert r.ok and r.jobs == () and r.execution.status == "empty_result"


def test_gte_total_relation_fails_the_job_stage_as_incomplete():
    a = adapter([job()])
    a.raw_override = {"_shards": {"total": 1, "successful": 1, "failed": 0},
                      "hits": {"total": {"value": 1, "relation": "gte"},
                               "hits": [{"_index": JOBS_INDEX, "_id": "a", "_source": JOB}]}}
    r = fetch_jobs(a, DS, EV, resolution())
    assert not r.ok and r.failure.code == "incomplete_results" and r.jobs == ()
    assert "gte" in r.failure.message


def test_generated_job_body_passes_the_strict_check_and_tampering_is_blocked():
    import copy
    from app.event_correlation.search import GeneratedQuery, check_body, run_search
    a, r = fetch([job()], style="text_keyword")
    body = copy.deepcopy(r.execution.query.body)
    assert check_body(body, ENTRY, fields=r.physical_fields) is None
    body["query"]["bool"]["filter"].append({"term": {"job_name": "x"}})        # queryable, but not resolved/approved here
    assert "approved exact-match" in check_body(body, ENTRY, fields=r.physical_fields)
    body2 = copy.deepcopy(r.execution.query.body)
    body2["_source"] = body2["_source"] + ["@timestamp"]
    q = r.execution.query
    a2 = adapter()
    ex = run_search(a2, ENTRY, GeneratedQuery(q.stage, q.pattern_id, q.index_pattern, body2, DS, "t"), fields=r.physical_fields)
    assert ex.status == "not_executed" and a2.searches == []


def test_job_response_without_a_total_or_with_an_understated_scalar_total_fails_the_stage():
    shards = {"total": 1, "successful": 1, "failed": 0}
    row = {"_index": JOBS_INDEX, "_id": "a", "_source": JOB}
    for raw in ({"_shards": shards, "hits": {"hits": []}},
                {"_shards": shards, "hits": {"hits": [row]}},
                {"_shards": shards, "hits": {"total": 0, "hits": [row]}}):
        a = adapter([job()])
        a.raw_override = raw
        r = fetch_jobs(a, DS, EV, resolution())
        assert not r.ok and r.failure.code == "endpoint_error" and "malformed" in r.failure.message and r.jobs == ()
    a = adapter([job()])
    a.raw_override = {"_shards": shards, "hits": {"total": 1, "hits": [row]}}
    ok = fetch_jobs(a, DS, EV, resolution())
    assert ok.ok and len(ok.jobs) == 1
