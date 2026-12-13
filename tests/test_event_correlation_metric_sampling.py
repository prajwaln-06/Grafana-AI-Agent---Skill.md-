"""Verify exact sample evidence and failure semantics after removing the evaluation grid."""
from datetime import timedelta

import pytest

from app import prometheus_client
from app.event_correlation import SlingshotEvent, TopologyFixture
from app.event_correlation import metric_query as mq
from app.event_correlation.correlate import assess, correlate
from app.event_correlation.event_query import EventRequest
from app.event_correlation.formatter import format_result, result_to_dict
from app.event_correlation.timeutil import parse_utc
from tests.event_correlation_fixtures import DS, EVENT, MAPPING_ROW, adapter, event, job, metric_adapter, metric_sample

EV = SlingshotEvent.from_source(EVENT, DS)
T = EV.event_timestamp
P = EV.port
START = T - timedelta(minutes=5)


def stored(samples=(), **options):
    source = metric_adapter(samples)
    for name, value in options.items():
        setattr(source, name, value)
    return source, mq.fetch_metric(source, DS, EV)


def engine(metric):
    req = EventRequest.create(DS, T, T)
    return correlate(adapter([event(), job()]), metric, TopologyFixture.from_rows([MAPPING_ROW]), req)


@pytest.mark.parametrize("value", [75, 76, 100])
def test_pre_window_sample_cannot_be_carried_into_the_window(value):
    source, result = stored([metric_sample(timestamp="2026-07-21T18:09:00Z", value=value)])
    assert result.ok and result.evidence == ()
    assert source.queries == [(mq.build_promql(P), T)]


def test_sample_one_millisecond_before_the_window_is_excluded_and_lower_bound_is_included():
    _, result = stored([metric_sample(timestamp=START - timedelta(milliseconds=1), value=99),
                        metric_sample(timestamp=START, value=100)])
    assert [(x.reason, x.timestamp) for x in result.exclusions] == [
        ("outside_window", START - timedelta(milliseconds=1))]
    assert [(e.sample.timestamp, e.sample.value) for e in result.evidence] == [(START, 100)]


def test_old_and_in_window_samples_are_separated_and_repeated_samples_are_folded():
    row = metric_sample(timestamp="2026-07-21T18:14:00Z")
    _, result = stored([metric_sample(timestamp="2026-07-21T18:09:00Z"), row, row])
    assert result.points_considered == 1 and len(result.evidence) == 1


def test_reported_timestamp_is_the_source_sample_and_never_relabelled():
    spike = "2026-07-21T18:13:01.100Z"
    _, result = stored([metric_sample(timestamp=spike)])
    assert result.evidence[0].sample.timestamp == parse_utc(spike)
    assert result.evidence[0].basis == "sample_time"


def test_range_vector_is_the_plain_selector_without_aggregation_or_threshold():
    _, result = stored()
    query = result.execution.query.as_dict()
    assert query["query"] == f'{mq.METRIC_NAME}{{location="{P}"}}[5m2ms]'
    assert query["query_type"] == "instant" and query["time"] == EVENT["EventTimestamp"]


def test_range_vector_escapes_the_port_as_one_label():
    assert mq.build_promql('x"y') == f'{mq.METRIC_NAME}{{location="x\\"y"}}[5m2ms]'


def test_one_metric_query_and_its_execution_are_reported_by_the_engine():
    result = engine(metric_adapter([metric_sample()]))
    queries = [q for q in result.generated_queries if q["data_source"] == "prometheus"]
    assert len(queries) == 1 and queries[0]["executed"] is True
    assert sum(e["stage"] == "metric_query" for e in result.executions) == 1


def test_multiple_series_remain_separate_even_with_identical_timestamps():
    _, result = stored([metric_sample(group="A"), metric_sample(group="B")])
    assert [dict(s.labels)["group"] for s in result.series] == ["A", "B"]
    assert len({e.sample.timestamp for e in result.evidence}) == 1


def test_engine_does_not_treat_only_pre_window_sample_as_a_finding():
    result = engine(metric_adapter([metric_sample(timestamp="2026-07-21T18:09:00Z")]))
    assert result.status == "completed"
    assert result.metric_evidence == () and "Congestion is unknown" in result.assessment


@pytest.mark.parametrize("raw", [
    {"resultType": "vector", "result": []},
    {"resultType": "matrix", "result": [{"metric": {"location": P}, "values": [[None, "100"]]}]},
    {"resultType": "matrix", "result": [{"metric": {"location": P}, "values": [["unknown", "100"]]}]},
    {"resultType": "matrix", "result": [{"metric": {"location": P}, "histograms": [[1, {}]]}]},
])
def test_invalid_or_unsupported_source_timestamp_prevents_completed_correlation(raw):
    source = metric_adapter([metric_sample(timestamp="2026-07-21T18:09:00Z")])
    source.raw_data_override = raw
    result = engine(source)
    data = result_to_dict(result)
    assert data["status"] == "stage_failed" and data["failure"]["stage"] == "metric_query"
    assert data["metric"]["series"] == [] and data["findings_presented"] is False
    assert "source" in format_result(result).lower()


def test_failed_retrieval_with_only_a_pre_window_sample_never_falls_back():
    source = metric_adapter([metric_sample(timestamp="2026-07-21T18:09:00Z")])
    source.override = prometheus_client.ExecutionOutcome("endpoint_error", error="source timestamps unavailable")
    result = engine(source)
    assert result.status == "stage_failed" and not result.metric_evidence and result.assessment is None
    assert len(source.queries) == 1 and "timestamp(" not in source.queries[0][0]


def test_conflicting_values_at_one_source_timestamp_are_rejected():
    _, result = stored([metric_sample(value=100), metric_sample(value=101)])
    assert not result.ok and result.evidence == () and "conflicting" in result.failure.message


@pytest.mark.parametrize("status", ["timeout", "endpoint_unreachable", "endpoint_error"])
def test_source_sample_fetch_failure_has_no_secondary_query(status):
    source, result = stored([metric_sample()], override=prometheus_client.ExecutionOutcome(status))
    assert not result.ok and result.failure.code == status and not result.evidence
    assert len(source.queries) == 1


@pytest.mark.parametrize("note", ["partial response", "some series were dropped"])
def test_backend_warnings_fail_closed_even_with_a_matrix(note):
    outcome = prometheus_client.ExecutionOutcome("empty_result", {"resultType": "matrix", "result": []},
                                                warnings=(note,))
    _, result = stored(override=outcome)
    assert result.failure.code == "endpoint_error" and not result.evidence


def test_raw_subsecond_spike_followed_by_normal_sample_is_retained():
    _, result = stored([metric_sample(timestamp="2026-07-21T18:13:01.100Z", value=100),
                        metric_sample(timestamp="2026-07-21T18:13:01.800Z", value=10)])
    assert result.sampling["samples_in_window"] == 2
    assert [(e.sample.timestamp, e.sample.value) for e in result.evidence] == [
        (parse_utc("2026-07-21T18:13:01.100Z"), 100)]


@pytest.mark.parametrize("offset", [0, 1, 40, 400, 999])
def test_every_stored_subsecond_sample_is_checked_without_scrape_assumptions(offset):
    source_time = parse_utc("2026-07-21T18:13:01Z") + timedelta(milliseconds=offset)
    _, result = stored([metric_sample(timestamp=source_time, value=80)])
    assert result.evidence[0].sample.timestamp == source_time


@pytest.mark.parametrize("samples,expected,phrase", [
    ([], "no_samples_in_window", "congestion is unknown"),
    ([metric_sample(value=75)], "present_in_window", "none exceeded 75"),
    ([metric_sample(value=10)], "present_in_window", "none exceeded 75"),
])
def test_negative_results_distinguish_empty_from_present(samples, expected, phrase):
    result = engine(metric_adapter(samples))
    assert result.status == "completed"
    assert not result.metric_evidence and result.metric_sampling["presence"] == expected
    assert phrase in format_result(result)
    payload = result_to_dict(result)
    metric_execution = next(item for item in payload["executions"] if item["stage"] == "metric_query")
    assert [point["value"] for series in metric_execution["series"] for point in series["points"]] == [
        sample["value"] for sample in samples
    ]


def test_sampling_details_are_in_the_text_and_structure():
    result = engine(metric_adapter([metric_sample()]))
    assert "Source sample timestamps" in format_result(result)
    assert result_to_dict(result)["metric"]["sampling"]["selector_window"] == "5m2ms"


def test_assessment_wording_matrix_distinguishes_unknown_telemetry():
    for jobs in ([], [object()]):
        for metric in ([], [object()]):
            code, text = assess(jobs, metric, presence="no_samples_in_window")
            assert bool(jobs) == ("potentially_affected" in code)
            assert ("Congestion is unknown" in text) is not bool(metric)
