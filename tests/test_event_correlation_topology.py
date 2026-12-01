"""Batch 1: topology fixture loading and time-valid lookup.

The rows below are small test-only fixtures built from the mentor document's
example; they are not production topology data.
"""
import json
from datetime import datetime, timezone

import pytest

from app.event_correlation import (
    DatasetContext, InvalidRecordError, InvalidTimestampError, TopologyFixture, TopologyMapping,
    TopologyStatus, training_dataset,
)

NEIGHBOR = "x1000c1s0b0n1h0"
T0 = "2026-07-21T00:00:00Z"
T1 = "2026-07-22T00:00:00Z"


def row(**over):
    base = {"cluster": "training-cluster", "neighbor": NEIGHBOR, "node_geoname": "x1000c1s0b0n1",
            "slurm_node": "nid033", "slurm_server": "training-wlm", "valid_from": T0, "valid_until": T1}
    base.update(over)
    return base


def resolve(rows, neighbor=NEIGHBOR, at="2026-07-21T18:15:00Z", dataset=None):
    return TopologyFixture.from_rows(rows).resolve(dataset or training_dataset(), neighbor, at)


def test_valid_mapping_resolves_with_evidence():
    r = resolve([row()])
    assert r.status is TopologyStatus.RESOLVED and r.resolved
    assert (r.mapping.node_geoname, r.mapping.slurm_node, r.mapping.slurm_server) == (
        "x1000c1s0b0n1", "nid033", "training-wlm")
    (m, c), = r.comparisons
    assert c.satisfied and c.lower_inclusive and not c.upper_inclusive
    assert r.as_dict()["comparisons"][0]["comparison"]["rule"] == "valid_from <= EventTimestamp < valid_until"


def test_missing_mapping_reports_no_mapping_and_invents_nothing():
    r = resolve([row(neighbor="x9999c0s0b0n0h0")])
    assert r.status is TopologyStatus.NO_MAPPING and r.mapping is None and r.valid_mappings == ()
    assert "exists" in r.message


def test_h0_removal_is_not_used_as_a_fallback():
    r = resolve([])  # empty fixture: no mapping, even though removing h0 would "work"
    assert r.status is TopologyStatus.NO_MAPPING and r.mapping is None


def test_expired_mapping_is_not_valid():
    r = resolve([row(valid_until="2026-07-21T18:00:00Z")])
    assert r.status is TopologyStatus.NO_MAPPING
    assert "outside their validity interval" in r.message
    assert r.comparisons[0][1].satisfied is False


def test_mapping_not_yet_valid():
    r = resolve([row(valid_from="2026-07-21T19:00:00Z")])
    assert r.status is TopologyStatus.NO_MAPPING


@pytest.mark.parametrize("at,expected", [
    ("2026-07-21T00:00:00Z", True),    # == valid_from: inclusive
    ("2026-07-20T23:59:59Z", False),   # just before
    ("2026-07-21T23:59:59Z", True),    # just inside
    ("2026-07-22T00:00:00Z", False),   # == valid_until: exclusive
])
def test_validity_boundaries(at, expected):
    assert resolve([row()], at=at).resolved is expected


def test_adjacent_intervals_resolve_unambiguously_at_the_shared_boundary():
    rows = [row(valid_until="2026-07-21T12:00:00Z", node_geoname="old", slurm_node="n1"),
            row(valid_from="2026-07-21T12:00:00Z", node_geoname="new", slurm_node="n2")]
    r = resolve(rows, at="2026-07-21T12:00:00Z")
    assert r.resolved and r.mapping.node_geoname == "new"
    assert resolve(rows, at="2026-07-21T11:59:59Z").mapping.node_geoname == "old"


def test_ambiguous_mappings_are_not_chosen():
    r = resolve([row(), row(node_geoname="other", slurm_node="nid099")])
    assert r.status is TopologyStatus.AMBIGUOUS and r.mapping is None
    assert len(r.valid_mappings) == 2


def test_identical_duplicate_rows_are_not_ambiguous_and_are_reported():
    r = resolve([row(), row()])
    assert r.resolved and len(r.valid_mappings) == 2 and "identical" in r.message


def test_other_cluster_rows_are_excluded_and_counted():
    r = resolve([row(cluster="other-cluster", node_geoname="wrong")])
    assert r.status is TopologyStatus.NO_MAPPING and r.excluded_other_cluster == 1
    assert "other clusters" in r.message
    r2 = resolve([row(cluster="other-cluster", node_geoname="wrong"), row()])
    assert r2.resolved and r2.mapping.node_geoname == "x1000c1s0b0n1" and r2.excluded_other_cluster == 1


def test_dataset_scope_selects_that_clusters_rows():
    rows = [row(), row(cluster="other-cluster", node_geoname="o", slurm_node="n9", slurm_server="o-wlm")]
    r = resolve(rows, dataset=DatasetContext("other-cluster"))
    assert r.resolved and r.mapping.slurm_server == "o-wlm"


def test_neighbor_match_is_exact_and_case_sensitive():
    assert resolve([row()], neighbor=NEIGHBOR.upper()).status is TopologyStatus.NO_MAPPING
    assert resolve([row()], neighbor=NEIGHBOR[:-2]).status is TopologyStatus.NO_MAPPING


def test_event_time_accepts_datetime_and_rejects_naive():
    fx = TopologyFixture.from_rows([row()])
    assert fx.resolve(training_dataset(), NEIGHBOR, datetime(2026, 7, 21, 18, 15, tzinfo=timezone.utc)).resolved
    with pytest.raises(InvalidTimestampError):
        fx.resolve(training_dataset(), NEIGHBOR, datetime(2026, 7, 21, 18, 15))
    with pytest.raises(InvalidTimestampError):
        fx.resolve(training_dataset(), NEIGHBOR, "2026-07-21T18:15:00")


@pytest.mark.parametrize("field", ["cluster", "neighbor", "node_geoname", "slurm_node", "slurm_server",
                                   "valid_from", "valid_until"])
def test_missing_required_fixture_field_is_rejected(field):
    r = row()
    del r[field]
    with pytest.raises(InvalidRecordError, match=field):
        TopologyFixture.from_rows([r])


@pytest.mark.parametrize("bad", [dict(slurm_node=""), dict(slurm_server=None), dict(neighbor=5)])
def test_invalid_fixture_values_are_rejected(bad):
    with pytest.raises(InvalidRecordError):
        TopologyFixture.from_rows([row(**bad)])


@pytest.mark.parametrize("bad", ["2026-07-21 00:00:00", "2026-07-21T00:00:00", "2026-07-21T00:00:00+05:30",
                                 "not-a-date", ""])
def test_non_utc_or_malformed_fixture_timestamps_are_rejected(bad):
    with pytest.raises(InvalidTimestampError):
        TopologyFixture.from_rows([row(valid_from=bad)])


def test_open_ended_or_inverted_validity_is_rejected():
    with pytest.raises(InvalidRecordError):
        TopologyFixture.from_rows([row(valid_until=None)])
    with pytest.raises(InvalidRecordError):
        TopologyFixture.from_rows([row(valid_from=T1, valid_until=T0)])
    with pytest.raises(InvalidRecordError):
        TopologyFixture.from_rows([row(valid_from=T0, valid_until=T0)])


def test_unexpected_fixture_field_is_rejected():
    with pytest.raises(InvalidRecordError, match="unexpected"):
        TopologyFixture.from_rows([row(rack="x1000")])


def test_one_bad_row_fails_the_whole_load():
    with pytest.raises(InvalidRecordError, match="#1"):
        TopologyFixture.from_rows([row(), row(slurm_node="")])


def test_json_file_loading_list_and_object_forms(tmp_path):
    p = tmp_path / "t.json"
    p.write_text(json.dumps([row()]))
    assert len(TopologyFixture.from_json_file(p)) == 1
    p.write_text(json.dumps({"mappings": [row(), row(neighbor="b")]}))
    assert len(TopologyFixture.from_json_file(p)) == 2
    p.write_text("{not json")
    with pytest.raises(InvalidRecordError, match="not valid JSON"):
        TopologyFixture.from_json_file(p)
    with pytest.raises(InvalidRecordError, match="cannot read"):
        TopologyFixture.from_json_file(tmp_path / "missing.json")
    p.write_text(json.dumps({"rows": []}))
    with pytest.raises(InvalidRecordError):
        TopologyFixture.from_json_file(p)


def test_lookup_is_deterministic_regardless_of_row_order():
    rows = [row(), row(node_geoname="other", slurm_node="nid099"), row(cluster="c2")]
    a = resolve(rows).as_dict()
    b = resolve(list(reversed(rows))).as_dict()
    assert a == b


def test_topology_mapping_from_row_roundtrip():
    m = TopologyMapping.from_row(row())
    assert m.as_dict() == row()
