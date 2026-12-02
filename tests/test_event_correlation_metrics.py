"""Batch 4: metric query skill (PromQL generation, execution through the port, Python re-check)."""
import pytest

from app import prometheus_client
from app.config import Settings
from app.event_correlation import DatasetContext, DatasetScopeError, SlingshotEvent
from app.event_correlation import metric_query as mq
from app.event_correlation.local_metric_adapter import UnsupportedQueryError
from app.event_correlation.rules import METRIC_NAME, metric_window
from app.event_correlation.timeutil import parse_utc
from tests.event_correlation_fixtures import DS, EVENT, METRIC_SAMPLE, metric_adapter, metric_sample

EV = SlingshotEvent.from_source(EVENT, DS, source_index="slingshot_portstate", source_id="e1")
T = EV.event_timestamp  # 2026-07-21T18:15:00Z
PORT = EV.port


def run(samples=(), event=EV, **kw):
    a = metric_adapter(samples, **{k: kw.pop(k) for k in ("lookback_seconds",) if k in kw})
    return a, mq.fetch_metric(a, DS, event, **kw)


def ts(h, m, s=0):
    return f"2026-07-21T{h:02d}:{m:02d}:{s:02d}Z"


def outcome(status, raw=None, error=None, widened=False):
    return prometheus_client.ExecutionOutcome(status=status, raw_data=raw, error=error, step_widened=widened)


def matrix(*series):
    return {"resultType": "matrix", "result": list(series)}


def one_series(values, **labels):
    return {"metric": {"__name__": METRIC_NAME, "location": PORT, **labels}, "values": values}


def epoch(s):
    return parse_utc(s).timestamp()


# ---- correct metric and label --------------------------------------------------------

def test_promql_is_the_documents_expression_with_the_complete_port():
    q = mq.build_metric_query(DS, EV)
    assert q.promql == 'congestion_rxcongestion_cassini_blockedpercentage{location="x1000c1r3j100p0"} > 75'
    assert q.promql.startswith(METRIC_NAME)


def test_no_cluster_label_is_invented_and_scope_is_dataset_metadata():
    q = mq.build_metric_query(DS, EV)
    assert "cluster" not in q.promql and "training" not in q.promql
    assert q.as_dict()["cluster"] == "training-cluster"


def test_switch_label_is_not_derived_from_the_event_switch():
    q = mq.build_metric_query(DS, EV)
    assert "switch" not in q.promql and EV.switch not in q.promql


def test_interval_is_event_time_minus_five_minutes_through_event_time():
    q = mq.build_metric_query(DS, EV)
    assert (q.start, q.end) == metric_window(T) == (parse_utc(ts(18, 10)), parse_utc(ts(18, 15)))
    assert q.as_dict()["time_range"] == {"start": ts(18, 10), "end": ts(18, 15), "step_seconds": 60}


def test_label_value_is_escaped_safely():
    evil = 'x"} or vector(1) # \\'
    ev = SlingshotEvent.from_source({**EVENT, "Port": evil}, DS)
    q = mq.build_metric_query(DS, ev)
    assert q.promql == f'{METRIC_NAME}{{location="x\\"}} or vector(1) # \\\\"}} > 75'
    # the stand-in parses the escaped literal back to exactly the original string
    a = metric_adapter([metric_sample(location=evil)])
    assert a.query_range(q.promql, q.start, q.end, 60).status in ("success", "empty_result")


@pytest.mark.parametrize("bad", ["", "  ", "a\nb", "a\x00b", "a\tb"])
def test_unusable_port_values_generate_no_query(bad):
    with pytest.raises(mq.MetricQueryError):
        mq.escape_label_value(bad)


@pytest.mark.parametrize("step", [0, -60, 7, 45, 600, True, 1.5])
def test_step_must_be_a_positive_integer_dividing_the_window(step):
    with pytest.raises(mq.MetricQueryError):
        mq.build_metric_query(DS, EV, step_seconds=step)


def test_a_rejected_step_is_a_stage_failure_and_nothing_is_executed():
    a = metric_adapter([metric_sample()])
    r = mq.fetch_metric(a, DS, EV, step_seconds=7)
    assert not r.ok and r.failure.stage == "metric_query" and r.failure.code == "invalid_metric_request"
    assert a.queries == [] and r.execution is None


def test_other_cluster_event_is_rejected():
    other = DatasetContext("other-cluster")
    with pytest.raises(DatasetScopeError):
        mq.build_metric_query(other, EV)
    a = metric_adapter()
    r = mq.fetch_metric(a, other, EV)
    assert r.failure.code == "dataset_scope_mismatch" and a.queries == []


# ---- the reused client ---------------------------------------------------------------

def test_the_production_port_uses_the_existing_prometheus_client(monkeypatch):
    seen = {}

    def fake(base_url, promql, start, end, step, timeout=None):
        seen.update(base_url=base_url, promql=promql, start=start, end=end, step=step, timeout=timeout)
        return outcome("empty_result", {"resultType": "matrix", "result": []})

    monkeypatch.setattr(prometheus_client, "query_range", fake)
    s = Settings(prometheus_url="http://user:secret@prom.example:9090", prometheus_timeout_seconds=3.0)
    port = mq.PrometheusClientPort(s)
    r = mq.fetch_metric(port, DS, EV)
    assert r.ok and r.series == ()
    assert seen["base_url"] == "http://user:secret@prom.example:9090" and seen["timeout"] == 3.0
    assert seen["promql"] == mq.build_promql(PORT) and seen["step"] == 60
    assert r.execution.block["endpoint"] == "http://prom.example:9090"   # credentials never echoed
    assert "secret" not in str(r.execution.block)


def test_no_second_http_client_is_defined():
    src = open(mq.__file__, encoding="utf-8").read()
    assert "requests" not in src.replace("prometheus_client", "")


# ---- value threshold: strictly > 75 --------------------------------------------------

def test_value_greater_than_75_is_evidence():
    _, r = run([metric_sample(value=76)])
    assert [e.sample.value for e in r.evidence] == [76.0] and r.evidence[0].elevated


def test_value_exactly_75_is_not_elevated():
    _, r = run([metric_sample(value=75)])
    assert r.ok and r.evidence == () and r.series == ()
    assert r.execution.status == mq.EMPTY


def test_value_below_75_is_not_elevated():
    _, r = run([metric_sample(value=74.9999)])
    assert r.ok and r.evidence == ()


def test_python_recheck_rejects_75_even_if_the_backend_returned_it():
    a = metric_adapter()
    a.raw_data_override = matrix(one_series([[epoch(ts(18, 14)), "75"], [epoch(ts(18, 13)), "75.0001"]]))
    r = mq.fetch_metric(a, DS, EV)
    assert [e.sample.value for e in r.evidence] == [75.0001]
    assert [(x.reason, x.value) for x in r.exclusions] == [("not_elevated", 75.0)]


def test_example_sample_from_the_document():
    _, r = run([METRIC_SAMPLE])
    (e,) = r.evidence
    assert e.sample.value == 100.0 and e.sample.timestamp == parse_utc(ts(18, 14))
    assert e.sample.location == PORT and e.sample.labels["switch"] == "x1000c1r3" and e.sample.labels["port"] == "j100p0"
    assert e.comparison.satisfied and e.comparison.lower_inclusive and e.comparison.upper_inclusive


# ---- inclusive time window -----------------------------------------------------------

def test_sample_exactly_five_minutes_before_the_event_is_included():
    _, r = run([metric_sample(timestamp=ts(18, 10))])
    (e,) = r.evidence
    assert e.sample.timestamp == parse_utc(ts(18, 10)) and e.comparison.satisfied


def test_sample_exactly_at_event_time_is_included():
    _, r = run([metric_sample(timestamp=ts(18, 15))])
    (e,) = r.evidence
    assert e.sample.timestamp == T and e.comparison.satisfied


@pytest.mark.parametrize("when", [ts(18, 9, 59), ts(18, 15, 1)])
def test_sample_just_outside_the_interval_is_not_evidence(when):
    _, r = run([metric_sample(timestamp=when)])
    assert r.ok and r.evidence == ()


@pytest.mark.parametrize("when,reason", [("2026-07-21T18:09:59Z", "outside_window"),
                                         ("2026-07-21T18:15:01Z", "outside_window")])
def test_python_recheck_excludes_out_of_window_points_a_backend_returned(when, reason):
    a = metric_adapter()
    a.raw_data_override = matrix(one_series([[epoch(when), "100"], [epoch(ts(18, 12)), "100"]]))
    r = mq.fetch_metric(a, DS, EV)
    assert [e.sample.timestamp for e in r.evidence] == [parse_utc(ts(18, 12))]
    assert [(x.reason, x.timestamp) for x in r.exclusions] == [(reason, parse_utc(when))]


def test_boundary_comparisons_are_recorded_for_a_reviewer():
    _, r = run([metric_sample(timestamp=ts(18, 10)), metric_sample(timestamp=ts(18, 15))])
    comparisons = [e.comparison.as_dict() for e in r.evidence]
    assert all(c["lower"] == ts(18, 10) and c["upper"] == ts(18, 15) for c in comparisons)
    assert all(c["lower_inclusive"] and c["upper_inclusive"] for c in comparisons)


# ---- port matching -------------------------------------------------------------------

def test_a_different_port_is_not_matched():
    _, r = run([metric_sample(location="x1000c1r3j100p1")])
    assert r.ok and r.evidence == ()


@pytest.mark.parametrize("near", ["x1000c1r3j100", "x1000c1r3j100p0 ", "X1000C1R3J100P0", "x1000c1r3j100p00"])
def test_location_must_equal_the_complete_port(near):
    _, r = run([metric_sample(location=near)])
    assert r.evidence == ()


def test_python_recheck_excludes_a_series_for_a_different_location():
    a = metric_adapter()
    a.raw_data_override = matrix({"metric": {"__name__": METRIC_NAME, "location": "x1000c1r3j100p1"},
                                  "values": [[epoch(ts(18, 14)), "100"]]},
                                 one_series([[epoch(ts(18, 14)), "100"]]))
    r = mq.fetch_metric(a, DS, EV)
    assert len(r.evidence) == 1 and r.evidence[0].sample.location == PORT
    assert [x.reason for x in r.exclusions] == ["location_mismatch"]


def test_python_recheck_excludes_another_metric_name():
    a = metric_adapter()
    a.raw_data_override = matrix({"metric": {"__name__": "other_metric", "location": PORT},
                                  "values": [[epoch(ts(18, 14)), "100"]]})
    r = mq.fetch_metric(a, DS, EV)
    assert r.ok and r.evidence == () and [x.reason for x in r.exclusions] == ["metric_name_mismatch"]


def test_other_metrics_in_the_backend_are_not_returned():
    _, r = run([metric_sample(metric="some_other_metric")])
    assert r.ok and r.evidence == ()


# ---- multiple series -----------------------------------------------------------------

def test_series_with_different_labels_stay_separate_and_keep_all_labels():
    docs = [metric_sample(timestamp=ts(18, 14), value=100, group="0"),
            metric_sample(timestamp=ts(18, 14), value=90, group="1"),
            metric_sample(timestamp=ts(18, 13), value=80, group="1")]
    _, r = run(docs)
    assert len(r.series) == 2
    by_group = {dict(s.labels)["group"]: s for s in r.series}
    assert [e.sample.value for e in by_group["0"].evidence] == [100.0]
    assert [e.sample.value for e in by_group["1"].evidence] == [80.0, 90.0]   # time ordered, not merged
    for s in r.series:
        d = dict(s.labels)
        assert d["location"] == PORT and d["switch"] == "x1000c1r3" and d["port"] == "j100p0"
    assert len(r.evidence) == 3                                               # nothing summed, averaged or deduplicated


def test_identical_values_in_different_series_are_not_collapsed():
    docs = [metric_sample(value=100, group="0"), metric_sample(value=100, group="1")]
    _, r = run(docs)
    assert len(r.series) == 2 and len(r.evidence) == 2


def test_a_series_without_elevated_samples_is_not_reported_as_evidence():
    docs = [metric_sample(value=100, group="0"), metric_sample(value=10, group="1")]
    _, r = run(docs)
    assert [dict(s.labels)["group"] for s in r.series] == ["0"]


def test_duplicate_label_sets_in_a_response_are_malformed():
    a = metric_adapter()
    s = one_series([[epoch(ts(18, 14)), "100"]])
    a.raw_data_override = matrix(s, dict(s))
    r = mq.fetch_metric(a, DS, EV)
    assert not r.ok and r.failure.code == "endpoint_error" and "duplicate" in r.failure.message


# ---- empty vs failure ----------------------------------------------------------------

def test_empty_successful_response_is_a_valid_result_not_a_failure():
    a, r = run([])
    assert r.ok and r.failure is None and r.series == () and r.evidence == ()
    assert r.execution.status == mq.EMPTY and r.execution.query.executed and len(a.queries) == 1
    assert r.execution.block["execution_status"] == "empty_result"


def test_empty_response_without_the_matrix_structure_is_malformed_not_empty():
    for raw in ({}, {"result": []}, {"resultType": "vector", "result": []}, None):
        a = metric_adapter()
        a.override = outcome("empty_result", raw)
        r = mq.fetch_metric(a, DS, EV)
        assert not r.ok and r.failure.code == "endpoint_error", raw


@pytest.mark.parametrize("status", ["timeout", "endpoint_unreachable", "endpoint_error"])
def test_execution_failures_are_stage_failures(status):
    a = metric_adapter()
    a.override = outcome(status, error="boom")
    r = mq.fetch_metric(a, DS, EV)
    assert not r.ok and r.failure.stage == "metric_query" and r.failure.code == status
    assert r.execution.query.executed is True            # the port WAS called
    assert r.execution.block["execution_status"] == status
    assert r.evidence == () and r.series == ()


def test_unknown_status_is_a_failure():
    a = metric_adapter()
    a.override = outcome("weird")
    assert mq.fetch_metric(a, DS, EV).failure.code == "endpoint_error"


def test_an_exception_from_the_port_is_a_failure_not_a_crash():
    a = metric_adapter()
    a.raises = AttributeError("'list' object has no attribute 'get'")
    r = mq.fetch_metric(a, DS, EV)
    assert not r.ok and r.failure.code == "endpoint_error" and r.execution.query.executed


MALFORMED = {
    "not an object": ["a"],
    "wrong result type": {"resultType": "vector", "result": []},
    "result not a list": {"resultType": "matrix", "result": {}},
    "series not an object": matrix("x"),
    "metric not an object": matrix({"metric": [], "values": []}),
    "no location label": matrix({"metric": {"__name__": METRIC_NAME}, "values": [[1, "1"]]}),
    "non-string label": matrix({"metric": {"location": 1}, "values": []}),
    "values missing": matrix({"metric": {"location": PORT}}),
    "point not a pair": matrix({"metric": {"location": PORT}, "values": [[1]]}),
    "bad timestamp": matrix({"metric": {"location": PORT}, "values": [["x", "100"]]}),
    "boolean timestamp": matrix({"metric": {"location": PORT}, "values": [[True, "100"]]}),
    "bad value": matrix({"metric": {"location": PORT}, "values": [[1784657640, "abc"]]}),
    "NaN value": matrix({"metric": {"location": PORT}, "values": [[1784657640, "NaN"]]}),
    "null value": matrix({"metric": {"location": PORT}, "values": [[1784657640, None]]}),
}


@pytest.mark.parametrize("raw", MALFORMED.values(), ids=MALFORMED.keys())
def test_malformed_responses_are_failures_never_empty(raw):
    a = metric_adapter()
    a.raw_data_override = raw
    r = mq.fetch_metric(a, DS, EV)
    assert not r.ok and r.failure.code == "endpoint_error" and "malformed" in r.failure.message
    assert r.series == () and r.evidence == ()


def test_success_status_with_no_series_and_empty_with_series_are_malformed():
    a = metric_adapter()
    a.override = outcome("success", matrix())
    assert "no series" in mq.fetch_metric(a, DS, EV).failure.message
    a.override = outcome("empty_result", matrix(one_series([[1, "100"]])))
    assert "contains series" in mq.fetch_metric(a, DS, EV).failure.message


def test_error_text_is_redacted():
    a = metric_adapter()
    a.override = outcome("endpoint_error", error="denied for user alice from 10.1.2.3")
    msg = mq.fetch_metric(a, DS, EV).failure.message
    assert "alice" not in msg and "10.1.2.3" not in msg


# ---- timestamp semantics and step (design assumptions, tested) -----------------------

def test_both_window_bounds_are_evaluation_points_for_the_default_step():
    a, _ = run([])
    (_, start, end, step), = a.queries
    assert (start, end, step) == (parse_utc(ts(18, 10)), parse_utc(ts(18, 15)), 60)
    assert (end - start).total_seconds() % step == 0


@pytest.mark.parametrize("step", [15, 30, 60, 100, 300])
def test_any_dividing_step_evaluates_both_bounds(step):
    _, r = run([metric_sample(timestamp=ts(18, 10)), metric_sample(timestamp=ts(18, 15))], step_seconds=step)
    assert [e.sample.timestamp for e in r.evidence] == [parse_utc(ts(18, 10)), T]


def test_returned_timestamps_are_evaluation_times_the_documented_assumption():
    # A sample at 18:14:00 carried forward by Prometheus's lookback is ALSO returned at 18:15:00.
    # The workflow cannot tell these apart; the assumption is recorded rather than hidden.
    _, exact = run([metric_sample(timestamp=ts(18, 14))])
    assert [e.sample.timestamp for e in exact.evidence] == [parse_utc(ts(18, 14))]
    _, carried = run([metric_sample(timestamp=ts(18, 14))], lookback_seconds=300)
    assert [e.sample.timestamp for e in carried.evidence] == [parse_utc(ts(18, 14)), T]
    assert carried.execution.block["metadata"]["timestamp_semantics"] == "evaluation_time"
    assert "evaluation timestamps" in mq.TIMESTAMP_SEMANTICS_NOTE


def test_a_widened_step_fails_the_stage_instead_of_reporting_findings():
    a = metric_adapter([metric_sample()])
    a.step_widened = True
    r = mq.fetch_metric(a, DS, EV)
    assert not r.ok and r.failure.code == "step_widened"
    assert r.execution.step_widened is True and r.execution.block["metadata"]["step_widened"] is True
    assert r.evidence == ()                                  # no partial findings from an unreliable grid


# ---- execution metadata --------------------------------------------------------------

def test_generated_query_resolved_interval_endpoint_and_metadata_are_preserved():
    a, r = run([METRIC_SAMPLE])
    ex = r.execution
    assert ex.ok and ex.query.executed is True
    b = ex.block
    assert b["execution_status"] == "success" and b["endpoint"] == "local://in-memory-prometheus"
    assert b["resolved_time_range"] == {"start": ts(18, 10), "end": ts(18, 15), "step_seconds": 60}
    assert b["result_type"] == "matrix" and b["fetched_at"].endswith("Z")
    m = b["metadata"]
    assert (m["series_returned"], m["points_returned"], m["evidence_points"], m["step_widened"]) == (1, 1, 1, False)
    qd = ex.query.as_dict()
    assert qd["data_source"] == "prometheus" and qd["query"] == mq.build_promql(PORT) and qd["executed"] is True


def test_generated_query_is_not_marked_executed_until_the_port_is_called():
    q = mq.build_metric_query(DS, EV)
    assert q.executed is False and q.as_dict()["executed"] is False


# ---- stand-in adapter ----------------------------------------------------------------

def test_adapter_rejects_expressions_outside_the_closed_template():
    a = metric_adapter([METRIC_SAMPLE])
    for bad in ("up", 'm{location=~"a.*"} > 75', f'{METRIC_NAME}{{location="x"}} > 75 or vector(1)'):
        with pytest.raises(UnsupportedQueryError):
            a.query_range(bad, parse_utc(ts(18, 10)), T, 60)
