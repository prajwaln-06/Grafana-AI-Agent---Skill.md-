"""Batch 1: dataset scope, UTC handling, source-record models, rules and data dictionary."""
from datetime import datetime, timedelta, timezone

import pytest

from app.event_correlation import (
    DatasetContext, DatasetScopeError, InvalidRecordError, InvalidTimestampError, MetricSample,
    SlingshotEvent, SlurmJob, UnknownFieldError, training_dataset,
)
from app.event_correlation import rules, schema
from app.event_correlation.timeutil import format_utc, parse_utc

DS = training_dataset()

EVENT = {"Switch": "x1000c1r3b0", "Port": "x1000c1r3j100p0", "PortType": "edge",
         "Neighbor": "x1000c1s0b0n1h0", "PortState": "LinkDown",
         "EventTimestamp": "2026-07-21T18:15:00Z", "TimeStamp": "2026-07-21T18:15:00Z",
         "@timestamp": "2026-07-21T18:15:10Z"}
JOB = {"server_name": "training-wlm", "job_id": "38646", "job_name": "network_test",
       "nodes_assigned": ["nid033", "nid034"], "geoname": "x1000c1s0b0n1", "geolocation": "x1000c1s0b0n1",
       "start_time": "2026-07-21T18:11:36Z", "end_time": "2026-07-21T18:21:44Z",
       "job_state": "COMPLETED", "exit_code": "0:0"}
SAMPLE = {"metric": "congestion_rxcongestion_cassini_blockedpercentage", "location": "x1000c1r3j100p0",
          "switch": "x1000c1r3", "port": "j100p0", "timestamp": "2026-07-21T18:14:00Z", "value": 100}


def dt(s):
    return parse_utc(s)


# ---- timestamps -------------------------------------------------------------------

def test_parse_utc_accepts_z_and_zero_offset():
    expected = datetime(2026, 7, 21, 18, 15, tzinfo=timezone.utc)
    assert parse_utc("2026-07-21T18:15:00Z") == expected
    assert parse_utc("2026-07-21T18:15:00+00:00") == expected
    assert parse_utc("2026-07-21T18:15:00z") == expected


@pytest.mark.parametrize("bad", ["2026-07-21T18:15:00", "2026-07-21T18:15:00+05:30", "x", "", "  ", None, 5,
                                 "2026-13-40T00:00:00Z"])
def test_parse_utc_rejects_naive_non_utc_and_garbage(bad):
    with pytest.raises(InvalidTimestampError):
        parse_utc(bad)


def test_format_utc_rejects_naive_datetime():
    with pytest.raises(InvalidTimestampError):
        format_utc(datetime(2026, 7, 21, 18, 15))


def test_format_utc_rejects_non_utc_datetime():
    ist = timezone(timedelta(hours=5, minutes=30))
    with pytest.raises(InvalidTimestampError):
        format_utc(datetime(2026, 7, 21, 18, 15, tzinfo=ist))
    with pytest.raises(InvalidTimestampError):
        format_utc("2026-07-21T18:15:00Z")


def test_format_utc_accepts_aware_utc():
    assert format_utc(datetime(2026, 7, 21, 18, 15, tzinfo=timezone.utc)) == "2026-07-21T18:15:00Z"
    assert format_utc(datetime(2026, 7, 21, 18, 15, tzinfo=timezone(timedelta(0)))) == "2026-07-21T18:15:00Z"


def test_format_roundtrip_and_fractional_seconds():
    assert format_utc(dt("2026-07-21T18:15:00Z")) == "2026-07-21T18:15:00Z"
    assert format_utc(dt("2026-07-21T18:15:00.5Z")) == "2026-07-21T18:15:00.5Z"


# ---- dataset scope ----------------------------------------------------------------

def test_training_cluster_scope():
    assert DS.cluster == "training-cluster"
    assert DS.as_dict() == {"cluster": "training-cluster", "source": "dataset_metadata"}


def test_dataset_requires_cluster():
    for bad in ("", "  ", None):
        with pytest.raises(InvalidRecordError):
            DatasetContext(bad)


def test_scope_mismatch_rejected_for_every_source_model():
    other = DatasetContext("other-cluster")
    with pytest.raises(DatasetScopeError):
        SlingshotEvent.from_source(EVENT, DS, record_scope=other)
    with pytest.raises(DatasetScopeError):
        SlurmJob.from_source(JOB, DS, record_scope=other)
    with pytest.raises(DatasetScopeError):
        MetricSample.from_source(SAMPLE, DS, record_scope=other)
    assert SlingshotEvent.from_source(EVENT, DS, record_scope=DS).dataset == DS


def test_cluster_is_not_read_from_or_added_to_source_documents():
    e = SlingshotEvent.from_source({**EVENT, "cluster": "other-cluster"}, DS)
    assert e.dataset.cluster == "training-cluster"
    assert "cluster" not in EVENT


# ---- event ------------------------------------------------------------------------

def test_event_preserves_all_fields_and_event_time_is_EventTimestamp():
    e = SlingshotEvent.from_source(EVENT, DS, source_index="slingshot_portstate", source_id="abc")
    assert e.is_edge_link_down
    assert e.event_timestamp == dt("2026-07-21T18:15:00Z")
    assert e.ingest_timestamp == dt("2026-07-21T18:15:10Z") != e.event_timestamp
    assert (e.switch, e.port, e.neighbor, e.port_type, e.port_state) == (
        "x1000c1r3b0", "x1000c1r3j100p0", "x1000c1s0b0n1h0", "edge", "LinkDown")
    d = e.as_dict()
    assert d["source"] == {"index": "slingshot_portstate", "id": "abc"} and d["cluster"] == "training-cluster"


def test_event_not_edge_or_not_linkdown_is_not_a_target():
    assert not SlingshotEvent.from_source({**EVENT, "PortType": "fabric"}, DS).is_edge_link_down
    assert not SlingshotEvent.from_source({**EVENT, "PortState": "LinkUp"}, DS).is_edge_link_down
    assert not SlingshotEvent.from_source({**EVENT, "PortState": "linkdown"}, DS).is_edge_link_down


def test_event_optional_timestamps_may_be_absent_but_not_invalid():
    doc = {k: v for k, v in EVENT.items() if k not in ("TimeStamp", "@timestamp")}
    e = SlingshotEvent.from_source(doc, DS)
    assert e.timestamp is None and e.ingest_timestamp is None
    with pytest.raises(InvalidTimestampError):
        SlingshotEvent.from_source({**EVENT, "@timestamp": "bad"}, DS)


@pytest.mark.parametrize("field", ["Switch", "Port", "PortType", "Neighbor", "PortState", "EventTimestamp"])
def test_event_missing_required_field(field):
    doc = {k: v for k, v in EVENT.items() if k != field}
    with pytest.raises(InvalidRecordError, match=field):
        SlingshotEvent.from_source(doc, DS)


def test_event_does_not_fall_back_to_ingest_timestamp():
    doc = {k: v for k, v in EVENT.items() if k != "EventTimestamp"}
    with pytest.raises(InvalidRecordError, match="EventTimestamp"):
        SlingshotEvent.from_source(doc, DS)


def test_event_rejects_blank_values_and_non_object():
    with pytest.raises(InvalidRecordError):
        SlingshotEvent.from_source({**EVENT, "Port": " "}, DS)
    with pytest.raises(InvalidRecordError):
        SlingshotEvent.from_source([], DS)
    with pytest.raises(InvalidTimestampError):
        SlingshotEvent.from_source({**EVENT, "EventTimestamp": "2026-07-21T18:15:00"}, DS)


# ---- job --------------------------------------------------------------------------

def test_job_identity_is_server_and_job_id():
    j = SlurmJob.from_source(JOB, DS, source_index="slurm_jobs-2026.07.21", source_id="1")
    assert j.identity == ("training-wlm", "38646")
    assert j.nodes_assigned == ("nid033", "nid034") and j.exit_code == "0:0" and j.job_state == "COMPLETED"
    assert j.as_dict()["start_time"] == "2026-07-21T18:11:36Z"
    other = SlurmJob.from_source({**JOB, "server_name": "other-wlm"}, DS)
    assert other.identity != j.identity


@pytest.mark.parametrize("bad", [38646, 38646.0, True, None, ["38646"], ""])
def test_job_id_must_be_a_string_numeric_is_rejected_not_coerced(bad):
    with pytest.raises(InvalidRecordError, match="job_id"):
        SlurmJob.from_source({**JOB, "job_id": bad}, DS)


@pytest.mark.parametrize("field", ["server_name", "job_id", "geoname", "start_time", "end_time"])
def test_job_missing_required_field(field):
    doc = {k: v for k, v in JOB.items() if k != field}
    with pytest.raises(InvalidRecordError, match=field):
        SlurmJob.from_source(doc, DS)


def test_job_optional_outcome_fields_may_be_absent():
    doc = {k: v for k, v in JOB.items() if k not in ("job_state", "exit_code", "job_name", "nodes_assigned")}
    j = SlurmJob.from_source(doc, DS)
    assert j.job_state is None and j.exit_code is None and j.nodes_assigned == ()


def test_job_invalid_timestamps_and_interval():
    with pytest.raises(InvalidTimestampError):
        SlurmJob.from_source({**JOB, "end_time": None}, DS)
    with pytest.raises(InvalidTimestampError):
        SlurmJob.from_source({**JOB, "start_time": "2026-07-21T18:11:36"}, DS)
    with pytest.raises(InvalidRecordError, match="before start_time"):
        SlurmJob.from_source({**JOB, "end_time": "2026-07-21T18:00:00Z"}, DS)
    with pytest.raises(InvalidRecordError):
        SlurmJob.from_source({**JOB, "nodes_assigned": "nid033"}, DS)


# ---- metric sample ----------------------------------------------------------------

def test_metric_sample_keeps_all_labels():
    s = MetricSample.from_source({**SAMPLE, "instance": "i-1"}, DS)
    assert s.location == "x1000c1r3j100p0" and s.value == 100.0
    assert s.labels == {"location": "x1000c1r3j100p0", "switch": "x1000c1r3", "port": "j100p0", "instance": "i-1"}
    assert s.as_dict()["timestamp"] == "2026-07-21T18:14:00Z"


def test_metric_sample_accepts_prometheus_string_values():
    s = MetricSample.build(DS, SAMPLE["metric"], {"location": "p"}, "2026-07-21T18:14:00Z", "75.5")
    assert s.value == 75.5


@pytest.mark.parametrize("bad", [None, True, "abc", float("nan"), float("inf"), "NaN"])
def test_metric_sample_rejects_bad_values(bad):
    with pytest.raises(InvalidRecordError):
        MetricSample.from_source({**SAMPLE, "value": bad}, DS)


def test_metric_sample_requires_location_and_timestamp():
    with pytest.raises(InvalidRecordError, match="location"):
        MetricSample.from_source({k: v for k, v in SAMPLE.items() if k != "location"}, DS)
    with pytest.raises(InvalidTimestampError):
        MetricSample.from_source({**SAMPLE, "timestamp": "2026-07-21T18:14:00"}, DS)


# ---- rules ------------------------------------------------------------------------

EV = dt("2026-07-21T18:15:00Z")


@pytest.mark.parametrize("delta,expected", [
    (timedelta(minutes=-5), True),                       # exactly 5 minutes before: inclusive
    (timedelta(minutes=-5, seconds=-1), False),          # just outside
    (timedelta(minutes=-5, seconds=1), True),
    (timedelta(0), True),                                # exactly at the event: inclusive
    (timedelta(seconds=1), False),                       # after the event
])
def test_metric_window_boundaries(delta, expected):
    c = rules.metric_window_comparison(EV + delta, EV)
    assert rules.in_metric_window(EV + delta, EV) is expected and c.satisfied is expected
    assert c.lower == dt("2026-07-21T18:10:00Z") and c.upper == EV
    assert c.lower_inclusive and c.upper_inclusive


@pytest.mark.parametrize("value,expected", [(100, True), (75.0001, True), (75, False), (74.99, False), (0, False)])
def test_threshold_is_strictly_greater_than_75(value, expected):
    assert rules.is_elevated(value) is expected


def test_half_open_interval_boundaries():
    start, end = dt("2026-07-21T18:11:36Z"), dt("2026-07-21T18:21:44Z")
    f = rules.half_open_contains
    assert not f(start, start - timedelta(seconds=1), end)   # before start
    assert f(start, start, end)                              # at start: inclusive
    assert f(start, EV, end)                                 # inside
    assert not f(start, end, end)                            # at end: exclusive
    assert f(start, end - timedelta(microseconds=1), end)


def test_document_constants():
    assert rules.METRIC_NAME == "congestion_rxcongestion_cassini_blockedpercentage"
    assert rules.ELEVATED_THRESHOLD == 75 and rules.METRIC_WINDOW == timedelta(minutes=5)


# ---- schema skill -----------------------------------------------------------------

def test_schema_lookup_is_exact_and_rejects_invented_fields():
    assert schema.lookup_field("slingshot_portstate", "EventTimestamp").type == "timestamp"
    assert schema.lookup_field("slurm_jobs-*", "job_id").type == "string"
    assert schema.lookup_field(schema.PORT_METRIC, "value").type == "number"
    for src, f in [("slingshot_portstate", "eventtimestamp"), ("slingshot_portstate", "cluster"),
                   ("slurm_jobs-*", "cluster"), (schema.PORT_METRIC, "cluster"), ("slurm_jobs-*", "node")]:
        with pytest.raises(UnknownFieldError):
            schema.lookup_field(src, f)
    with pytest.raises(UnknownFieldError):
        schema.fields_for("nope")


def test_schema_covers_exactly_the_documented_fields():
    names = lambda s: {f.name for f in schema.fields_for(s)}
    assert names("slingshot_portstate") == {"Switch", "Port", "PortType", "Neighbor", "PortState",
                                            "EventTimestamp", "TimeStamp", "@timestamp"}
    assert names("slurm_jobs-*") == {"server_name", "job_id", "job_name", "nodes_assigned", "geoname",
                                     "geolocation", "start_time", "end_time", "job_state", "exit_code", "@timestamp"}
    assert names(schema.TOPOLOGY) == {"cluster", "neighbor", "node_geoname", "slurm_node", "slurm_server",
                                      "valid_from", "valid_until"}
    schema.require_known_fields("slingshot_portstate", ["Port", "Neighbor"])
    assert schema.lookup_field("slingshot_portstate", "EventTimestamp").unit == "UTC ISO-8601"


# ---- exact-match semantics --------------------------------------------------------

def test_exact_match_fields_follow_the_documented_rules():
    em = schema.exact_match_fields
    assert set(em("slingshot_portstate")) == {"Port", "PortType", "Neighbor", "PortState"}
    assert set(em("slurm_jobs-*")) == {"server_name", "job_id", "geoname"}
    assert set(em(schema.PORT_METRIC)) == {"location"}
    assert set(em(schema.TOPOLOGY)) == {"cluster", "neighbor", "node_geoname", "slurm_server"}


def test_non_matched_fields_are_not_exact_match():
    for src, f in [("slingshot_portstate", "Switch"), ("slingshot_portstate", "EventTimestamp"),
                   ("slurm_jobs-*", "start_time"), (schema.PORT_METRIC, "switch"),
                   (schema.PORT_METRIC, "value"), (schema.TOPOLOGY, "slurm_node")]:
        spec = schema.lookup_field(src, f)
        assert not spec.exact_match and spec.exact_match_rule is None


def test_every_exact_match_field_names_its_rule():
    for src in schema.sources():
        for spec in schema.fields_for(src):
            assert spec.exact_match == (spec.exact_match_rule is not None)
    assert "location" in schema.lookup_field(schema.PORT_METRIC, "location").exact_match_rule


def test_dictionary_makes_no_physical_mapping_claims():
    from dataclasses import fields
    names = {f.name for f in fields(schema.FieldSpec)}
    assert names == {"name", "type", "unit", "note", "exact_match", "exact_match_rule"}
    for src in schema.sources():
        assert not any(".keyword" in s.name for s in schema.fields_for(src))
