"""Checkpoint 3 correction: source-sample time vs evaluation time, and evaluation-step resolution."""
import json

import pytest

from app import prometheus_client
from app.event_correlation import SlingshotEvent, TopologyFixture
from app.event_correlation import metric_query as mq
from app.event_correlation.correlate import ASSESSMENT_AFFECTED, assess, correlate
from app.event_correlation.event_query import EventRequest
from app.event_correlation.formatter import format_result, result_to_dict
from app.event_correlation.timeutil import parse_utc
from tests.event_correlation_fixtures import (
    DS, EVENT, MAPPING_ROW, METRIC_NAME, adapter, event, job, metric_adapter, metric_sample,
)

EV = SlingshotEvent.from_source(EVENT, DS, source_index="slingshot_portstate", source_id="e1")
T = EV.event_timestamp
PORT = EV.port
REQ = EventRequest.create(DS, "2026-07-21T18:00:00Z", "2026-07-21T19:00:00Z")
TOPO = TopologyFixture.from_rows([MAPPING_ROW])
LOOKBACK = 300     # Prometheus's default lookback: an older sample is carried forward to later evaluation points


def ts(h, m, s=0):
    return f"2026-07-21T{h:02d}:{m:02d}:{s:02d}Z"


def fetch(samples, *, lookback=LOOKBACK, **kw):
    a = metric_adapter(samples, lookback_seconds=lookback)
    return a, mq.fetch_metric(a, DS, EV, **kw)


def full(samples, *, lookback=LOOKBACK, adapter_setup=None, **kw):
    m = metric_adapter(samples, lookback_seconds=lookback)
    if adapter_setup:
        adapter_setup(m)
    return m, correlate(adapter([event(), job()]), m, TOPO, REQ, **kw)


# ======================= issue 1: source-sample time vs evaluation time =======================

def test_a_sample_before_the_window_carried_into_it_is_not_evidence():
    """The reported example: a 18:09 sample returned at the 18:10 evaluation point must not pass 18:10-18:15."""
    a, r = fetch([metric_sample(timestamp=ts(18, 9))])
    # the backend DID return points inside the window (lookback carry-forward) ...
    primary = a.query_range(mq.build_promql(PORT), parse_utc(ts(18, 10)), T, 1)
    assert primary.status == "success" and primary.raw_data["result"][0]["values"][0][0] == parse_utc(ts(18, 10)).timestamp()
    # ... but the source sample is from 18:09:00, so it is excluded, not reported
    assert r.ok and r.evidence == () and r.series == ()
    (x,) = r.exclusions
    assert (x.reason, x.basis, x.timestamp) == ("outside_window", "sample_time", parse_utc(ts(18, 9)))
    assert x.evaluation_times[0] == parse_utc(ts(18, 10))
    assert r.basis == "sample_time" and r.sampling["recovery"]["status"] == "recovered"


def test_sample_one_millisecond_before_the_window_is_excluded_and_the_lower_bound_is_included():
    _, before = fetch([metric_sample(timestamp="2026-07-21T18:09:59.999Z")])
    assert before.evidence == () and before.exclusions[0].reason == "outside_window"
    _, at = fetch([metric_sample(timestamp=ts(18, 10))])
    assert [e.sample.timestamp for e in at.evidence] == [parse_utc(ts(18, 10))]


def test_old_and_in_window_samples_are_separated_and_lookback_repeats_are_folded():
    a, r = fetch([metric_sample(timestamp=ts(18, 9)), metric_sample(timestamp=ts(18, 14))])
    (e,) = r.evidence
    assert e.sample.timestamp == parse_utc(ts(18, 14)) and e.basis == "sample_time"
    # the one sample was returned at every evaluation point from 18:14:00 to 18:15:00, but it is ONE evidence record
    assert e.evaluation_times[0] == parse_utc(ts(18, 14)) and e.evaluation_times[-1] == T and len(e.evaluation_times) == 61
    assert [x.timestamp for x in r.exclusions] == [parse_utc(ts(18, 9))]


def test_the_reported_timestamp_is_the_source_sample_even_when_returned_later():
    _, r = fetch([metric_sample(timestamp=ts(18, 12))])
    (e,) = r.evidence
    assert e.sample.timestamp == parse_utc(ts(18, 12))            # not 18:15:00, where lookback also returns it
    assert e.comparison.subject == "source sample timestamp"


def test_the_companion_is_the_plain_selector_in_timestamp_over_the_same_range_and_step():
    a, r = fetch([metric_sample()])
    (p, s1, e1, st1), (c, s2, e2, st2) = a.queries
    assert c == f'timestamp({METRIC_NAME}{{location="{PORT}"}})' and "> 75" not in c   # timestamp() needs a plain selector
    assert p == mq.build_promql(PORT) and (s1, e1, st1) == (s2, e2, st2)
    assert r.companion.query.role == "timestamp_companion" and r.companion.query.executed
    assert "cluster" not in c


def test_companion_escapes_the_port_like_the_primary_query():
    evil = 'x"} or vector(1) #'
    assert mq.build_timestamp_promql(evil) == f'timestamp({METRIC_NAME}{{location="x\\"}} or vector(1) #"}})'


def test_both_queries_and_executions_are_reported_by_the_engine():
    m, r = full([metric_sample()])
    assert [q["stage"] for q in r.generated_queries][-2:] == ["metric_query", "metric_timestamp_query"]
    assert [q["role"] for q in r.generated_queries[-2:]] == ["primary", "timestamp_companion"]
    ex = {e["stage"]: e for e in r.executions}
    assert ex["metric_timestamp_query"]["execution_status"] == "success" and ex["metric_timestamp_query"]["role"] == "timestamp_companion"
    assert r.metric_basis == "sample_time"


def test_multiple_series_are_joined_on_their_labels_not_on_position():
    docs = [metric_sample(timestamp=ts(18, 9), group="0"), metric_sample(timestamp=ts(18, 14), group="1")]
    _, r = fetch(docs)
    assert [(dict(s.labels)["group"], s.evidence[0].sample.timestamp) for s in r.series] == [("1", parse_utc(ts(18, 14)))]
    assert [dict(x.labels)["group"] for x in r.exclusions] == ["0"]


def test_the_engine_output_for_a_carried_sample_is_not_a_finding():
    m, r = full([metric_sample(timestamp=ts(18, 9))])
    assert r.metric_evidence == () and r.assessment_code == "potentially_affected_no_elevated_congestion"
    text = format_result(r)
    assert "value 100" not in text.split("Source records")[0]
    assert "source sample 2026-07-21T18:09:00Z: outside_window (returned at evaluation time 2026-07-21T18:10:00Z" in text


# ---- recovery unavailable: evaluation-time evidence, never "a raw sample in the window" ----

def unsupported(m):
    m.timestamp_supported = False


def test_without_raw_times_the_evidence_is_labelled_evaluation_time_and_not_a_sample_claim():
    m, r = full([metric_sample(timestamp=ts(18, 9))], adapter_setup=unsupported)
    assert r.status == "completed" and r.failure is None and r.metric_basis == "evaluation_time"
    (e,) = r.metric_evidence
    assert e.basis == "evaluation_time" and e.comparison.subject == "metric evaluation timestamp"
    assert e.evaluation_times[0] == parse_utc(ts(18, 10))
    # one run, not one record per second
    assert len(r.metric_evidence) == 1 and len(e.evaluation_times) > 200
    text = format_result(r)
    assert "source sample time not established" in text
    assert "value 100 at" not in text                                   # the raw-sample wording is not used
    assert r.assessment_code == "potentially_affected_with_elevated_congestion_evaluation_time_only"
    assert "not claimed that an elevated sample itself occurred in the window" in r.assessment
    assert r.assessment != ASSESSMENT_AFFECTED
    lim = " ".join(r.limitations)
    assert "Source sample times could not be recovered" in lim and "unknown function" in lim
    assert "possibly from before the window" in lim


def test_the_fallback_is_reported_not_hidden_in_the_structured_output():
    _, r = full([metric_sample()], adapter_setup=unsupported)
    d = result_to_dict(r)
    assert d["metric"]["timestamp_basis"] == "evaluation_time"
    assert d["metric"]["sampling"]["recovery"]["status"] == "unavailable"
    assert d["metric"]["series"][0]["samples"][0]["timestamp_basis"] == "evaluation_time"
    assert any(e["stage"] == "metric_timestamp_query" and e["execution_status"] == "endpoint_error" for e in d["executions"])
    assert "timestamp basis: evaluation time only" in format_result(r)
    json.dumps(d)


def test_the_fallback_still_applies_the_window_and_threshold_to_evaluation_points():
    m = metric_adapter([metric_sample(value=75)], lookback_seconds=LOOKBACK)
    m.timestamp_supported = False
    r = mq.fetch_metric(m, DS, EV)
    assert r.ok and r.evidence == () and r.basis == "evaluation_time"


def _bad(raw):
    return lambda m: setattr(m, "timestamp_raw_data_override", raw)


def _series(values, **labels):
    return {"metric": {"location": PORT, "switch": "x1000c1r3", "port": "j100p0", "group": "0", **labels}, "values": values}


E14 = parse_utc(ts(18, 14)).timestamp()
RECOVERY_FAILURES = {
    "empty companion": {"resultType": "matrix", "result": []},
    "no point at the evaluation time": {"resultType": "matrix", "result": [_series([[E14 - 1, "1784657640"]])]},
    "raw time after evaluation time": {"resultType": "matrix", "result": [_series([[E14, str(E14 + 5)]])]},
    "other series only": {"resultType": "matrix", "result": [_series([[E14, str(E14)]], group="9")]},
}


@pytest.mark.parametrize("raw", RECOVERY_FAILURES.values(), ids=RECOVERY_FAILURES.keys())
def test_an_inconsistent_companion_falls_back_instead_of_guessing(raw):
    m = metric_adapter([metric_sample(timestamp=ts(18, 14))], lookback_seconds=0)
    m.timestamp_raw_data_override = raw
    r = mq.fetch_metric(m, DS, EV, step_seconds=60)
    assert r.ok and r.basis == "evaluation_time" and r.sampling["recovery"]["status"] == "unavailable"
    assert r.sampling["recovery"]["reason"]
    assert all(e.basis == "evaluation_time" for e in r.evidence)


def test_one_source_sample_with_two_values_is_inconsistent():
    p = {"resultType": "matrix", "result": [_series([[E14, "100"], [E14 + 60, "90"]])]}
    c = {"resultType": "matrix", "result": [_series([[E14, str(E14)], [E14 + 60, str(E14)]])]}
    m = metric_adapter(); m.raw_data_override = p; m.timestamp_raw_data_override = c
    r = mq.fetch_metric(m, DS, EV, step_seconds=60)
    assert r.basis == "evaluation_time" and "different values" in r.sampling["recovery"]["reason"]


@pytest.mark.parametrize("setup,reason", [
    (lambda m: setattr(m, "timestamp_override", prometheus_client.ExecutionOutcome(status="timeout", error="t/o")), "timeout"),
    (lambda m: setattr(m, "timestamp_raises", AttributeError("boom")), "endpoint_error"),
    (lambda m: setattr(m, "timestamp_step_widened", True), "step was widened"),
    (lambda m: setattr(m, "timestamp_raw_data_override", {"resultType": "vector", "result": []}), "malformed")])
def test_companion_failures_degrade_the_basis_but_do_not_fail_the_stage(setup, reason):
    m = metric_adapter([metric_sample()], lookback_seconds=LOOKBACK); setup(m)
    r = mq.fetch_metric(m, DS, EV)
    assert r.ok and r.basis == "evaluation_time" and reason in r.sampling["recovery"]["reason"]


def test_a_failing_primary_query_never_runs_the_companion():
    m = metric_adapter([metric_sample()])
    m.override = prometheus_client.ExecutionOutcome(status="timeout", error="t/o")
    r = mq.fetch_metric(m, DS, EV)
    assert not r.ok and len(m.queries) == 1 and r.companion is None


def test_recovery_with_no_elevated_points_still_reports_the_basis():
    _, r = fetch([metric_sample(value=10)])
    assert r.ok and r.evidence == () and r.basis == "sample_time" and r.sampling["recovery"]["status"] == "recovered"


def test_raw_times_have_millisecond_precision():
    _, r = fetch([metric_sample(timestamp="2026-07-21T18:12:15.250Z")])
    assert r.evidence[0].sample.timestamp == parse_utc("2026-07-21T18:12:15.250Z")


# ======================= issue 2: evaluation-step resolution =======================

SCRAPE = 15


def scraped(spike_at=ts(18, 12, 15), group="1", value=100, low=10):
    """A 15 s scrape over 18:08-18:16 with a single elevated sample."""
    out, t = [], parse_utc(ts(18, 8))
    for i in range(0, 8 * 60 // SCRAPE + 1):
        when = t.timestamp() + i * SCRAPE
        stamp = parse_utc(ts(18, 8)).__class__.fromtimestamp(when, tz=t.tzinfo).strftime("%Y-%m-%dT%H:%M:%SZ")
        out.append(metric_sample(timestamp=stamp, value=value if stamp == spike_at else low, group=group))
    return out


def test_a_coarse_step_misses_a_short_spike_between_evaluation_points():
    """The reported concern, reproduced: a one-sample spike on a 15 s scrape disappears at a 60 s step."""
    _, coarse = fetch(scraped(), step_seconds=60)
    assert coarse.evidence == ()
    _, fine = fetch(scraped(), step_seconds=15)
    assert [e.sample.timestamp for e in fine.evidence] == [parse_utc(ts(18, 12, 15))]


def test_the_default_step_is_fine_enough_to_catch_a_spike_without_knowing_the_scrape_interval():
    assert mq.DEFAULT_STEP_SECONDS == 1
    _, r = fetch(scraped())
    assert [e.sample.timestamp for e in r.evidence] == [parse_utc(ts(18, 12, 15))] and r.evidence[0].elevated
    assert r.sampling["coverage"] == "scrape_interval_unknown"


def test_a_negative_result_with_an_unknown_scrape_interval_is_qualified_everywhere():
    m, r = full([metric_sample(value=10)])
    text = format_result(r)
    assert "no value > 75 found at the evaluated points (step 1s; scrape interval not confirmed)" in text
    assert "Samples between evaluation points are not guaranteed to have been checked" in r.assessment
    assert "does not show that no sample in the window exceeded 75" in r.assessment
    assert "every sample in the window was checked" in " ".join(r.limitations)     # stated as what is NOT shown
    assert r.metric_sampling["coverage"] == "scrape_interval_unknown" and r.metric_sampling["scrape_interval_seconds"] is None
    low = text.lower()
    assert "all samples" not in low and "no sample exceeded" not in low and "no congestion" not in low


def test_a_known_scrape_interval_justifies_the_step_and_wording():
    m, r = full([metric_sample(value=10)], scrape_interval_seconds=15, metric_step_seconds=15)
    assert r.metric_sampling["coverage"] == "step_not_coarser_than_scrape_interval"
    assert "(step 15s, not coarser than the 15s scrape interval)" in format_result(r)
    assert "not justified by a confirmed scrape interval" not in " ".join(r.limitations)
    assert "scrape interval: 15s (supplied by the caller)" in format_result(r)
    # even then the claim is limited to the evaluated points
    assert "at the evaluated points" in r.assessment and "every sample" not in r.assessment


def test_a_step_coarser_than_a_known_scrape_interval_is_rejected_before_any_query():
    m = metric_adapter([metric_sample()])
    r = mq.fetch_metric(m, DS, EV, step_seconds=60, scrape_interval_seconds=15)
    assert not r.ok and r.failure.code == "step_coarser_than_scrape_interval" and m.queries == []
    with pytest.raises(mq.MetricQueryError):
        mq.build_metric_query(DS, EV, step_seconds=60, scrape_interval_seconds=15)


@pytest.mark.parametrize("bad", [0, -5, True, 1.5, "15"])
def test_scrape_interval_must_be_a_positive_integer(bad):
    with pytest.raises(mq.MetricQueryError):
        mq.build_metric_query(DS, EV, scrape_interval_seconds=bad)


def test_observed_sample_spacing_is_reported_as_an_observation_not_a_scrape_interval():
    _, r = fetch(scraped())
    sp = r.sampling["observed_sample_spacing"]
    assert sp["min_gap_seconds"] == sp["max_gap_seconds"] == 15.0 and sp["series"] == 1
    assert r.sampling["coverage"] == "scrape_interval_unknown"            # observed spacing does NOT confirm coverage
    _, rr = fetch(scraped(), scrape_interval_seconds=15)
    assert rr.coverage_confirmed


def test_samples_spaced_closer_than_the_step_are_flagged():
    docs = [metric_sample(timestamp="2026-07-21T18:12:00.000Z", value=10),
            metric_sample(timestamp="2026-07-21T18:12:00.250Z", value=10),
            metric_sample(timestamp="2026-07-21T18:13:00.000Z", value=10)]
    m = metric_adapter(docs, lookback_seconds=0)
    m.timestamp_raw_data_override = {"resultType": "matrix", "result": [_series(
        [[parse_utc(ts(18, 12)).timestamp(), "1784657520.000"], [parse_utc(ts(18, 12)).timestamp() + 1, "1784657520.250"]])]}
    r = mq.fetch_metric(m, DS, EV)
    assert r.sampling["coverage"] == "samples_may_be_skipped"
    assert "observed samples were spaced closer than the step" in assess((), (), coverage=r.sampling["coverage"], step_seconds=1)[1]


def test_the_sampling_details_are_in_the_text_and_structure():
    _, r = full(scraped())
    text, d = format_result(r), result_to_dict(r)
    assert "Metric sampling" in text and "timestamp basis: source sample time (recovered with a timestamp() companion query)" in text
    assert "evaluation step: 1s; scrape interval: not confirmed" in text
    assert "an observation, not a verified scrape interval" in text
    assert d["metric"]["sampling"]["observed_sample_spacing"]["min_gap_seconds"] == 15.0


def test_the_limitation_names_the_missing_scrape_interval_source():
    _, r = full([metric_sample()])
    lim = " ".join(r.limitations)
    assert "existing Prometheus client cannot read it from the backend" in lim
    assert "replaced by a newer one before the next evaluation point is never returned" in lim


# ---- the assessment wording is a pure function of basis and coverage -----------------

def test_assess_wording_matrix():
    _, r = full([metric_sample()])
    jobs, ev = r.jobs, r.metric_evidence
    assert assess(jobs, ev) == ("potentially_affected_with_elevated_congestion", ASSESSMENT_AFFECTED)
    code, text = assess(jobs, ev, basis="evaluation_time")
    assert code.endswith("_evaluation_time_only") and "source sample time could not be established" in text
    code, text = assess((), ev, basis="evaluation_time")
    assert code == "no_overlapping_job_elevated_congestion_evaluation_time_only"
    assert "Elevated congestion samples" not in text and "not claimed" in text
    assert "Samples between evaluation points are not guaranteed" in assess(jobs, (), coverage="scrape_interval_unknown", step_seconds=1)[1]
    assert "not guaranteed" not in assess(jobs, (), coverage="step_not_coarser_than_scrape_interval", step_seconds=5,
                                          scrape_interval_seconds=15)[1]
    assert "limited to the data sources and rules used" in assess((), (), step_seconds=1)[1]
