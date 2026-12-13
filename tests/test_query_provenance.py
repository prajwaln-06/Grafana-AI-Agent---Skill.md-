import json
from pathlib import Path

import pytest

from app.query_provenance import ProvenanceError, load_source_links, validate_dependent_query


SKILLS = Path(__file__).resolve().parents[1] / "skills"
EVENT_REF = "references/opensearch-logs/slingshot-portstate.md"
JOB_REF = "references/opensearch-logs/slurm-jobs.md"
METRIC_REF = "references/slingshot/congestion.md"
EVENT_TIME = "2026-12-13T13:00:34Z"
PORT = "x1000c4r1j24p1"
NEIGHBOR = "x1000c1s0b0n1h0"
NODE = "x1000c1s0b0n1"


@pytest.fixture
def links():
    return load_source_links(SKILLS)


@pytest.fixture
def parent():
    return {
        "reference_used": EVENT_REF,
        "query": {"query": {"term": {"Port": "absent-port"}}},
        "execution": {
            "execution_status": "success",
            "hits": [{"fields": {"Neighbor": NEIGHBOR, "Port": PORT, "EventTimestamp": EVENT_TIME}}],
        },
    }


def test_links_are_documented_in_both_reference_files(links):
    assert [(link.id, link.source.reference, link.source.name, link.target.reference, link.target.kind,
             link.target.name, link.transform) for link in links] == [
        ("neighbor-to-job-geoname", EVENT_REF, "Neighbor", JOB_REF, "field", "geoname", "strip_suffix_regex"),
        ("port-to-congestion-location", EVENT_REF, "Port", METRIC_REF, "label", "location", "identity"),
    ]
    examples = [("x1000c1s0b0n1h0", "x1000c1s0b0n1"), ("x1000c1r3j100p0", "x1000c1r3j100p0")]
    for link, (supplied, expected) in zip(links, examples, strict=True):
        source = (SKILLS / link.source.reference).read_text(encoding="utf-8").split("## Linking to other sources")[1]
        target = (SKILLS / link.target.reference).read_text(encoding="utf-8").split("## Linking from other sources")[1]
        assert link.apply(supplied) == expected
        for section in (source.split("\n## ", 1)[0], target.split("\n## ", 1)[0]):
            assert all(f"`{value}`" in section for value in (link.id, link.source.name, link.target.name,
                                                            supplied, expected))


def _job_entry(*filters, reference=JOB_REF):
    return {"data_source": "opensearch", "reference_used": reference,
            "query": {"query": {"bool": {"filter": list(filters)}}}}


def test_opensearch_terms_and_times_are_checked(links, parent):
    query = _job_entry({"term": {"geoname.keyword": {"value": NODE}}},
                       {"terms": {"server_name": ["training-wlm", "auxiliary-wlm"]}},
                       {"range": {"start_time": {"lte": EVENT_TIME}}},
                       {"range": {"end_time": {"gt": EVENT_TIME}}})
    ask = "Which jobs on training-wlm and auxiliary-wlm were running?"
    assert validate_dependent_query(query, ask, [parent], links, required_values=[NODE]) is None

    assert "server_name" in validate_dependent_query(query, "Which jobs on training-wlm?", [parent], links)
    query["query"]["query"]["bool"]["filter"][-1]["range"]["end_time"]["gt"] = "2026-12-13T13:01:34Z"
    assert "end_time" in validate_dependent_query(query, ask, [parent], links)


@pytest.mark.parametrize("field, value, reference, parent_reference", [
    ("geoname", "x1000c1s0b0n2", JOB_REF, EVENT_REF),
    ("server_name", NODE, JOB_REF, EVENT_REF),
    ("geoname", NODE, "references/other.md", EVENT_REF),
    ("geoname", NODE, JOB_REF, "references/other.md"),
    ("Port", "absent-port", JOB_REF, EVENT_REF),
])
def test_only_actual_evidence_and_the_declared_target_can_supply_a_join(
        links, parent, field, value, reference, parent_reference):
    query = _job_entry({"term": {field: value}}, reference=reference)
    assert "absent from the question and parent evidence" in validate_dependent_query(
        query, "Find jobs associated with the event.", [{**parent, "reference_used": parent_reference}], links)


def test_required_opensearch_entity_needs_a_positive_singleton_filter(links, parent):
    for clause in (
        {"bool": {"should": [{"term": {"geoname": NODE}}]}},
        {"bool": {"must_not": [{"term": {"geoname": NODE}}]}},
        {"terms": {"geoname": [NODE, NEIGHBOR]}},
    ):
        assert "unfiltered" in validate_dependent_query(_job_entry(clause), "Find jobs.", [parent], links,
                                                       required_values=[NODE])


def test_prometheus_selector_and_anchor_can_use_parent_rows(links, parent):
    query = {"data_source": "prometheus", "reference_used": METRIC_REF,
             "query": f'congestion_rxcongestion_cassini_blockedpercentage{{location="{PORT}"}} > 75',
             "time_range": {"from": f"{EVENT_TIME}-5m", "to": EVENT_TIME, "step": "15s"}}
    assert validate_dependent_query(query, "Was the port congested?", [parent], links, required_values=[PORT]) is None
    not_executed = {**parent, "execution": {**parent["execution"], "execution_status": "endpoint_error"}}
    assert "location" in validate_dependent_query(query, "Was the port congested?", [not_executed], links)
    query["time_range"]["from"] = "2026-12-13T13:00:35Z-5m"
    assert "from" in validate_dependent_query(query, "Was the port congested?", [parent], links)


def test_prometheus_labels_and_timestamps_from_series():
    parent = {"execution": {"execution_status": "success", "series": [
        {"labels": {"host": 'lab"node'}, "points": [{"timestamp": EVENT_TIME, "value": 36.0}]},
    ]}}
    query = {"data_source": "prometheus", "query": r'temperature{host="lab\"node"}',
             "time_range": {"time": EVENT_TIME}}
    assert validate_dependent_query(query, "Find its temperature.", [parent], (), required_values=['lab"node']) is None
    query["query"] += " @ 1760000000"
    assert "PromQL @" in validate_dependent_query(query, "Find its temperature.", [parent], ())
    assert validate_dependent_query(query, "Evaluate at Unix time 1760000000.", [parent], ()) is None


@pytest.mark.parametrize("selector, expected", [
    ('temperature{host="node1"}', "absent"),
    ('temperature{host!="node10"}', "unfiltered"),
    ('temperature{host=~"node.*"}', "literal matcher"),
    ('temperature # {host="node10"}', "unfiltered"),
    ('temperature{__name__="node10"}', "unfiltered"),
    ('temperature{host="[REDACTED_IP]"}', "no verifiable literal"),
])
def test_prometheus_cannot_use_substrings_or_non_literal_entity_filters(selector, expected):
    query = {"data_source": "prometheus", "query": selector, "time_range": {"time": "now"}}
    required = ["node10"] if expected in ("unfiltered", "literal matcher") else []
    assert expected in validate_dependent_query(query, "Read temperature for node10.", [], (), required_values=required)


@pytest.mark.parametrize("transform, before, after", [
    ({"type": "identity"}, "Rack-07", "Rack-07"),
    ({"type": "strip_prefix_regex", "pattern": "rack-"}, "rack-07", "07"),
    ({"type": "strip_prefix_regex", "pattern": "rack-"}, "work-rack-07", "work-rack-07"),
    ({"type": "strip_suffix_regex", "pattern": "-replica"}, "rack-replica", "rack"),
    ({"type": "strip_suffix_regex", "pattern": "-replica"}, "rack-replica-07", "rack-replica-07"),
    ({"type": "lowercase"}, "Rack-07", "rack-07"),
    ({"type": "uppercase"}, "Rack-07", "RACK-07"),
])
def test_links_accept_declared_transforms_for_new_references(tmp_path, transform, before, after):
    refs = tmp_path / "references"
    refs.mkdir()
    (refs / "rack.md").write_text("# Rack", encoding="utf-8")
    (refs / "ticket.md").write_text("# Ticket", encoding="utf-8")
    (refs / "source-links.json").write_text(json.dumps([{
        "id": "rack-to-ticket", "from": {"reference": "references/rack.md", "label": "rack"},
        "to": {"reference": "references/ticket.md", "field": "asset"}, "transform": transform,
    }]), encoding="utf-8")
    parent = {"reference_used": "references/rack.md",
              "execution": {"execution_status": "success", "series": [{"labels": {"rack": before}}]}}
    query = _job_entry({"term": {"asset": after}}, reference="references/ticket.md")
    assert validate_dependent_query(query, "Find the ticket for that rack.", [parent], load_source_links(tmp_path)) is None


def test_unapproved_transform_fails_closed(tmp_path):
    refs = tmp_path / "references"
    refs.mkdir()
    (refs / "source-links.json").write_text(json.dumps([{
        "id": "unapproved", "from": {}, "to": {}, "transform": {"type": "replace"},
    }]), encoding="utf-8")
    with pytest.raises(ProvenanceError, match="unsupported transform"):
        load_source_links(tmp_path)
