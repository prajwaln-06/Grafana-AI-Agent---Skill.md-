"""Batch 5: correlation engine, evidence output, failure handling, formatter and redaction."""
import json

import pytest

from app import opensearch_client, prometheus_client
from app.event_correlation import TopologyFixture
from app.event_correlation.correlate import ASSESSMENT_AFFECTED, assess, correlate
from app.event_correlation.event_query import EventRequest
from app.event_correlation.formatter import format_result, result_to_dict
from app.event_correlation.local_adapter import LocalSearchAdapter
from app.event_correlation.models import CorrelationStatus as S
from app.opensearch_catalog.redaction import RedactionPolicy
from tests.event_correlation_fixtures import (
    DS, JOBS_INDEX, MAPPING_ROW, METRIC_SAMPLE, adapter, event, job, jobs_mapping, metric_adapter, metric_sample,
    portstate_mapping,
)

REQ = EventRequest.create(DS, "2026-07-21T18:00:00Z", "2026-07-21T19:00:00Z")
TOPO = TopologyFixture.from_rows([MAPPING_ROW])

EXPECTED_SUMMARY = """\
Event:             LinkDown at 2026-07-21T18:15:00Z
Switch / port:     x1000c1r3b0 / x1000c1r3j100p0
Neighbor:          x1000c1s0b0n1h0
Mapped node:       x1000c1s0b0n1 (nid033)
Overlapping job:   training-wlm / 38646
Job interval:      2026-07-21T18:11:36Z to 2026-07-21T18:21:44Z
Job outcome:       COMPLETED, exit code 0:0
Metric evidence:   value 100 at 2026-07-21T18:14:00Z on the same port
Assessment:        Potentially affected; performance impact is not established.
"""


def go(docs=None, samples=None, topo=TOPO, req=REQ, search=None, metric=None, **kw):
    s = search or adapter([event(), job()] if docs is None else docs)
    m = metric or metric_adapter([METRIC_SAMPLE] if samples is None else samples)
    return s, m, correlate(s, m, topo, req, **kw)


class FailNth(LocalSearchAdapter):
    """Fails the nth search. Mappings and other searches still work."""
    def __init__(self, nth, outcome, docs):
        super().__init__(docs, mappings={"slingshot_portstate": portstate_mapping(), "slurm_jobs-*": jobs_mapping()})
        self.nth, self.outcome = nth, outcome

    def search(self, index_pattern, body):
        if len(self.searches) + 1 == self.nth:
            self.searches.append((index_pattern, body))
            return self.outcome
        return super().search(index_pattern, body)


def stage(r, name):
    return next(s for s in r.stages if s.stage == name)


# ---- full success ---------------------------------------------------------------------

def test_full_successful_correlation_matches_the_documents_expected_output():
    _, _, r = go()
    assert r.status == S.COMPLETED.value and r.failure is None
    assert format_result(r).startswith(EXPECTED_SUMMARY + "\n")
    assert r.assessment == ASSESSMENT_AFFECTED and r.assessment_code == "potentially_affected_with_elevated_congestion"
    assert [s.outcome for s in r.stages] == ["completed"] * 4


def test_each_source_is_queried_once_in_order_and_the_queries_are_marked_executed():
    s, m, r = go()
    assert [q["stage"] for q in r.generated_queries] == ["event_query", "job_query", "metric_query"]
    assert all(q["executed"] is True for q in r.generated_queries)
    assert len(s.searches) == 2 and len(m.queries) == 1


def test_assessment_never_claims_failure_causation_or_slowdown():
    _, _, r = go()
    text = format_result(r)
    assert "Potentially affected" in text
    for stmt in ("does not establish causation or performance degradation",
                 "does not imply that no slowdown occurred",
                 "potentially affected, not proven failed or slowed",
                 "LinkDown event alone does not prove performance degradation"):
        assert stmt in text
    low = r.assessment.lower()
    assert "caused" not in low and "root cause" not in low and "degraded" not in low


def test_successful_job_outcome_does_not_suppress_the_potentially_affected_assessment():
    _, _, r = go([event(), job(job_state="COMPLETED", exit_code="0:0")])
    assert r.jobs[0].job.job_state == "COMPLETED" and r.assessment == ASSESSMENT_AFFECTED
    assert "does not imply that no slowdown occurred" in " ".join(r.limitations)


# ---- empty findings: valid results ----------------------------------------------------

def test_no_matching_event_is_a_completed_empty_result():
    s, m, r = go([job()])
    assert r.status == S.NO_EVENT.value and r.failure is None and r.event is None
    assert stage(r, "event_query").outcome == "completed_empty"
    assert [stage(r, n).outcome for n in ("topology_lookup", "job_query", "metric_query")] == ["not_run"] * 3
    assert len(s.searches) == 1 and m.queries == []
    assert r.jobs == () and r.metric_evidence == () and r.assessment is None
    assert "No edge-port LinkDown event" in format_result(r)


def test_no_valid_topology_mapping_stops_without_assuming_one():
    s, m, r = go(topo=TopologyFixture.from_rows([{**MAPPING_ROW, "valid_from": "2026-07-22T00:00:00Z",
                                                  "valid_until": "2026-07-23T00:00:00Z"}]))
    assert r.status == S.TOPOLOGY_UNRESOLVED.value and r.topology.status.value == "no_mapping"
    assert stage(r, "topology_lookup").outcome == "unresolved" and stage(r, "job_query").outcome == "not_run"
    assert len(s.searches) == 1 and m.queries == []          # no job query, no metric query
    assert r.jobs == () and r.assessment is None
    text = format_result(r)
    assert "could not be completed" in text and "No mapping was assumed" in text


def test_h0_removal_is_never_used_as_a_fallback():
    _, _, r = go(topo=TopologyFixture.from_rows([]))
    assert r.status == S.TOPOLOGY_UNRESOLVED.value and r.jobs == ()


def test_ambiguous_topology_chooses_nothing():
    topo = TopologyFixture.from_rows([MAPPING_ROW, {**MAPPING_ROW, "node_geoname": "x1000c1s0b0n9", "slurm_node": "nid099"}])
    s, m, r = go(topo=topo)
    assert r.status == S.TOPOLOGY_UNRESOLVED.value and r.topology.status.value == "ambiguous"
    assert len(s.searches) == 1 and m.queries == [] and r.jobs == ()
    assert "ambiguous" in format_result(r)


def test_no_overlapping_jobs_is_valid_and_the_metric_stage_still_runs():
    _, m, r = go([event(), job(end_time="2026-07-21T18:15:00Z")])          # end is exclusive
    assert r.status == S.COMPLETED.value and r.jobs == () and len(r.metric_evidence) == 1
    assert r.assessment_code == "no_overlapping_job_elevated_congestion" and len(m.queries) == 1
    assert stage(r, "job_query").outcome == "completed_empty"
    assert "Overlapping job:   none" in format_result(r)


def test_no_elevated_samples_is_valid_and_not_a_failure():
    _, _, r = go(samples=[metric_sample(value=75)])
    assert r.status == S.COMPLETED.value and r.metric_evidence == () and len(r.jobs) == 1
    assert r.assessment_code == "potentially_affected_no_elevated_congestion"
    assert stage(r, "metric_query").outcome == "completed_empty"
    assert "samples were present, and none exceeded 75" in format_result(r)


def test_nothing_found_anywhere_is_still_a_completed_result_with_a_limited_statement():
    _, _, r = go([event()], samples=[])
    assert r.status == S.COMPLETED.value and r.assessment_code == "no_overlapping_job_congestion_unknown"
    assert "Congestion is unknown" in r.assessment


@pytest.mark.parametrize("jobs,metric,code", [(1, 1, "potentially_affected_with_elevated_congestion"),
                                              (1, 0, "potentially_affected_no_elevated_congestion"),
                                              (0, 1, "no_overlapping_job_elevated_congestion"),
                                              (0, 0, "no_overlapping_job_no_elevated_congestion")])
def test_assess_is_pure_and_total(jobs, metric, code):
    _, _, r = go()
    assert assess(r.jobs[:jobs], r.metric_evidence[:metric])[0] == code


# ---- event selection outcomes ---------------------------------------------------------

def test_several_events_need_clarification_and_nothing_is_picked():
    s, m, r = go([event("e1"), event("e2", EventTimestamp="2026-07-21T18:20:00Z")])
    assert r.status == S.NEEDS_CLARIFICATION.value and r.event is None
    assert len(s.searches) == 1 and m.queries == [] and "Which event do you mean" in r.message


def test_truncated_event_results_never_conclude_absence():
    _, _, r = go([event("e1", Port="p1"), event("e2", Port="p2"), event("e3", Port="p3")],
                 req=EventRequest.create(DS, "2026-07-21T18:00:00Z", "2026-07-21T19:00:00Z", max_events=2))
    assert r.status in (S.NEEDS_CLARIFICATION.value, S.INCOMPLETE.value) and r.status != S.NO_EVENT.value


def test_duplicate_event_documents_are_one_event_and_kept_as_evidence():
    _, _, r = go([event("e1"), event("e2"), job()])
    assert r.status == S.COMPLETED.value and len(r.selection.duplicates) == 1
    assert "Duplicate event documents" in format_result(r)


# ---- jobs and duplicates --------------------------------------------------------------

def test_multiple_jobs_and_duplicate_documents():
    docs = [event(),
            job("j1"), job("j2", geolocation="x1000c1s0b0n1"),                          # same job, two documents
            job("j3", job_id="40000", job_name="other", start_time="2026-07-21T18:14:00Z", end_time="2026-07-21T18:16:00Z"),
            job("j4", server_name="other-wlm"),                                         # other server: excluded
            job("j5", job_id="38646", server_name="other-wlm")]                         # same job_id, other server
    _, _, r = go(docs)
    assert [(j.job.server_name, j.job.job_id) for j in r.jobs] == [("training-wlm", "38646"), ("training-wlm", "40000")]
    assert r.jobs[0].duplicate_documents == 2
    d = result_to_dict(r)
    assert [j["duplicate_documents"] for j in d["jobs"]] == [2, 1]
    assert all(j["assessment_label"] == "Potentially affected" for j in d["jobs"])
    text = format_result(r)
    assert text.count("Overlapping job:") == 2 and "training-wlm / 40000" in text and "2 document(s)" in text
    assert "other-wlm" not in text.split("Source records")[0]


def test_disagreeing_duplicate_documents_are_reported():
    _, _, r = go([event(), job("j1"), job("j2", job_state="FAILED")])
    assert r.jobs[0].inconsistent_fields == ("job_state",)
    assert "disagree on job_state" in " ".join(r.limitations)


def test_job_outcome_missing_is_not_invented():
    d = [event(), job()]
    d[1][2].pop("job_state")
    d[1][2].pop("exit_code")
    _, _, r = go(d)
    assert "Job outcome:       not reported" in format_result(r)


# ---- metrics --------------------------------------------------------------------------

def test_multiple_metric_series_are_listed_separately_with_their_labels():
    _, _, r = go(samples=[metric_sample(value=100, group="0"), metric_sample(value=90, group="1")])
    assert len(r.metric_series) == 2 and len(r.metric_evidence) == 2
    text = format_result(r)
    assert "value 100 at 2026-07-21T18:14:00Z on the same port [group=0, location=x1000c1r3j100p0" in text
    assert "group=1" in text and "value 90" in text
    assert "average" not in text.lower() and "sum" not in text.lower().split("assumptions")[0]


def test_series_with_masked_label_values_remain_distinguishable_in_the_response():
    samples = [metric_sample(instance="10.8.1.10"), metric_sample(instance="10.8.1.11")]
    _, _, result = go(samples=samples)
    series = result_to_dict(result)["metric"]["series"]
    assert [s["labels"]["instance"] for s in series] == ["[REDACTED_IP]", "[REDACTED_IP]"]
    assert [s["series_id"] for s in series] == [1, 2]


def test_metric_for_another_port_is_not_evidence():
    _, _, r = go(samples=[metric_sample(location="x1000c1r3j100p1")])
    assert r.metric_evidence == ()


# ---- failure at each dependent stage: no partial findings -----------------------------

TIMEOUT = opensearch_client.ExecutionOutcome(status="timeout", error="timed out")


def assert_no_findings(r, stage_name, code):
    assert r.status == S.STAGE_FAILED.value and r.failed_stage == stage_name
    assert r.failure.stage == stage_name and r.failure.code == code
    assert r.jobs == () and r.metric_evidence == () and r.metric_series == ()
    assert r.assessment is None and r.assessment_code is None
    d = result_to_dict(r)
    assert d["findings_presented"] is False and d["jobs"] == [] and d["metric"]["series"] == [] and d["assessment"] is None
    text = format_result(r)
    assert "No correlation findings are presented" in text and "Overlapping job" not in text and "Assessment:" not in text


def test_event_stage_source_failure():
    s = FailNth(1, TIMEOUT, [event(), job()])
    _, m, r = go(search=s)
    assert_no_findings(r, "event_query", "timeout")
    assert stage(r, "event_query").executed is True and m.queries == []
    assert r.generated_queries[0]["executed"] is True


def test_event_stage_mapping_unavailable_means_no_query_is_executed():
    s = LocalSearchAdapter([event(), job()], mappings={})          # no _mapping: nothing may be sent
    _, m, r = go(search=s)
    assert r.status == S.STAGE_FAILED.value and r.failed_stage == "event_query"
    assert s.searches == [] and r.generated_queries == () and stage(r, "event_query").executed is False


def test_job_stage_failure_withholds_everything_after_it():
    s = FailNth(2, TIMEOUT, [event(), job()])
    _, m, r = go(search=s)
    assert_no_findings(r, "job_query", "timeout")
    assert r.event is not None and r.topology is not None             # inputs kept as context, not findings
    assert m.queries == [] and stage(r, "metric_query").outcome == "not_run"


def test_job_stage_incomplete_results_fail_instead_of_a_partial_job_list():
    docs = [event()] + [job(f"j{i}", job_id=str(i)) for i in range(3)]
    _, m, r = go(docs, max_job_documents=2)
    assert_no_findings(r, "job_query", "incomplete_results")


def test_job_stage_invalid_document_fails_the_stage():
    _, _, r = go([event(), job(job_id=38646)])
    assert_no_findings(r, "job_query", "invalid_source_record")


@pytest.mark.parametrize("outcome,code", [
    (prometheus_client.ExecutionOutcome(status="timeout", error="t/o"), "timeout"),
    (prometheus_client.ExecutionOutcome(status="endpoint_unreachable", error="refused"), "endpoint_unreachable"),
    (prometheus_client.ExecutionOutcome(status="endpoint_error", error="500"), "endpoint_error")])
def test_metric_stage_failure_withholds_the_job_findings_that_did_complete(outcome, code):
    m = metric_adapter([METRIC_SAMPLE])
    m.override = outcome
    s, _, r = go(metric=m)
    assert_no_findings(r, "metric_query", code)
    assert stage(r, "job_query").outcome == "completed"               # it ran, but its findings are not presented
    assert "Findings from stages that completed are withheld" in format_result(r)
    assert [q["stage"] for q in r.generated_queries] == ["event_query", "job_query", "metric_query"]
    assert r.generated_queries[-1]["executed"] is True


def test_metric_stage_malformed_response_is_a_failure_not_empty():
    m = metric_adapter()
    m.raw_data_override = {"resultType": "matrix", "result": "nope"}
    _, _, r = go(metric=m)
    assert_no_findings(r, "metric_query", "endpoint_error")


def test_metric_stage_altered_request_is_a_failure():
    m = metric_adapter([METRIC_SAMPLE])
    m.override = prometheus_client.ExecutionOutcome(status="success", step_widened=True)
    _, _, r = go(metric=m)
    assert_no_findings(r, "metric_query", "endpoint_error")


def test_metric_request_rejected_before_execution_is_not_reported_as_executed():
    s, m, r = go([event(Port="port\ninvalid"), job()])
    assert_no_findings(r, "metric_query", "invalid_metric_request")
    assert m.queries == [] and stage(r, "metric_query").executed is False
    assert all(q["stage"] != "metric_query" for q in r.generated_queries)


def test_failed_empty_distinction_is_visible_in_the_stage_records():
    _, _, empty = go(samples=[])
    m = metric_adapter()
    m.override = prometheus_client.ExecutionOutcome(status="timeout", error="x")
    _, _, failed = go(metric=m)
    assert stage(empty, "metric_query").outcome == "completed_empty" and empty.failure is None
    assert stage(failed, "metric_query").outcome == "failed" and failed.failure is not None


def test_a_registry_failure_becomes_a_stage_failure(monkeypatch):
    from app.event_correlation import event_query
    from app.opensearch_catalog.registry import RegistryError
    monkeypatch.setattr(event_query, "get_event_registry", lambda: (_ for _ in ()).throw(RegistryError("bad")))
    _, _, r = go()
    assert r.status == S.STAGE_FAILED.value and r.failed_stage == "event_query"


# ---- evidence completeness ------------------------------------------------------------

def test_evidence_is_complete_for_a_successful_run():
    _, _, r = go()
    d = result_to_dict(r)
    assert d["event"]["source"] == {"index": "slingshot_portstate", "id": "e1"}
    assert d["event"]["Switch"] == "x1000c1r3b0" and d["event"]["@timestamp"] == "2026-07-21T18:15:10Z"
    assert d["topology"]["mapping"]["slurm_node"] == "nid033" and d["topology"]["comparisons"]
    job_d = d["jobs"][0]
    assert job_d["source"] == [{"index": JOBS_INDEX, "id": "j1", "geoname": "x1000c1s0b0n1"}]
    assert job_d["time_comparison"]["satisfied"] and job_d["time_comparison"]["upper_inclusive"] is False
    smp = d["metric"]["series"][0]["samples"][0]
    assert smp["time_comparison"]["lower_inclusive"] and smp["time_comparison"]["upper_inclusive"]
    assert d["metric"]["series"][0]["labels"]["switch"] == "x1000c1r3"
    assert [q["executed"] for q in d["generated_queries"]] == [True, True, True]
    assert {e["stage"] for e in d["executions"]} == {"event_query", "topology_lookup", "job_query", "metric_query"}
    for e in d["executions"]:
        assert "execution_status" in e and "resolved_time_range" in e
    assert d["executions"][3]["endpoint"] and d["executions"][3]["fetched_at"]
    assert d["metric"]["timestamp_basis"] == "sample_time" and d["metric"]["sampling"]["method"] == "instant_range_vector"
    assert d["dataset"] == {"cluster": "training-cluster", "source": "dataset_metadata"}
    assert d["assumptions"] and d["limitations"] and d["assessment"]["code"]
    json.dumps(d)                                                       # the structured result is serialisable


def test_prometheus_query_has_no_cluster_label_and_opensearch_queries_have_no_cluster_field():
    _, _, r = go()
    for q in r.generated_queries:
        assert "cluster" not in json.dumps(q["query"])


def test_the_text_shows_what_was_actually_executed():
    _, _, r = go()
    text = format_result(r)
    assert text.count("[executed]") == 3 and "NOT executed" not in text
    assert 'congestion_rxcongestion_cassini_blockedpercentage{location="x1000c1r3j100p0"}[5m2ms]' in text


def test_other_cluster_data_is_not_used():
    topo = TopologyFixture.from_rows([{**MAPPING_ROW, "cluster": "other-cluster"}])
    _, _, r = go(topo=topo)
    assert r.status == S.TOPOLOGY_UNRESOLVED.value and r.topology.excluded_other_cluster == 1


# ---- output / redaction conventions ---------------------------------------------------

def test_user_names_and_ip_addresses_are_redacted_in_text_and_structure_but_queries_stay_exact():
    _, _, r = go([event(), job(job_name="login by alice from 10.1.2.3 bob@example.com")])
    d, text = result_to_dict(r), format_result(r)
    for out in (json.dumps(d), text):
        assert "alice" not in out and "10.1.2.3" not in out and "bob@example.com" not in out
    assert "[REDACTED_USER]" in text and "[REDACTED_IP]" in text
    assert d["redaction"]["applied"] and d["redaction"]["redacted_ip_addresses"] >= 1
    assert d["generated_queries"] == list(r.generated_queries)           # not altered
    assert d["jobs"][0]["job"]["job_id"] == "38646" and d["event"]["Port"] == "x1000c1r3j100p0"   # identifiers survive


def test_redaction_can_be_switched_off_by_policy():
    _, _, r = go([event(), job(job_name="login by alice")])
    assert "alice" in format_result(r, RedactionPolicy(mask_usernames=False, ip_mode="off"))


def test_error_text_in_the_failure_output_is_redacted():
    m = metric_adapter()
    m.override = prometheus_client.ExecutionOutcome(status="endpoint_error", error="denied for user alice at 10.9.8.7")
    _, _, r = go(metric=m)
    out = format_result(r)
    assert "alice" not in out and "10.9.8.7" not in out


def test_no_raw_documents_are_emitted():
    _, _, r = go()
    d = result_to_dict(r)
    assert "_source" not in json.dumps(d["jobs"]) and "_source" not in json.dumps(d["event"])


def test_other_unrequested_fields_are_not_added_to_the_output():
    d = result_to_dict(go()[2])
    assert set(d) == {"status", "findings_presented", "message", "dataset", "event", "event_selection", "event_exclusions",
                      "topology", "jobs", "job_exclusions", "metric", "assessment", "failure", "stages", "executions",
                      "assumptions", "limitations", "generated_queries", "redaction"}
