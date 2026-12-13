import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app import label_discovery, opensearch_client, pipeline, prometheus_client, query_provenance
from app.catalog.loader import load_catalog
from app.catalog.rules import apply_rules


EVENT = "references/opensearch-logs/slingshot-portstate.md"
JOB = "references/opensearch-logs/slurm-jobs.md"
METRIC = "references/slingshot/congestion.md"
AT = "2026-12-13T13:00:34Z"
PORT = "x1000c4r1j24p1"
NODE = "x1000c1s0b0n1"
METRIC_NAME = "congestion_rxcongestion_cassini_blockedpercentage"
QUESTION = (f"When the Slingshot edge link on port {PORT} went down at {AT}, "
            "which Slurm jobs were running and was its port congested?")


def route(*, linked_metric=False):
    return {"matched_references": [
        {"intent_id": "q1", "reference_path": EVENT, "data_source": "opensearch", "depends_on": [],
         "ask": f"Find the Slingshot edge link going down on port {PORT} at {AT}."},
        {"intent_id": "q2", "reference_path": JOB, "data_source": "opensearch", "depends_on": ["q1"],
         "ask": "Find the jobs active on the connected node at the event time."},
        {"intent_id": "q3", "reference_path": METRIC, "data_source": "prometheus",
         "depends_on": ["q1"] if linked_metric else [],
         "ask": "Look up congestion on the selected event port." if linked_metric else
                f"Look up congestion on port {PORT} over five minutes ending at {AT}."},
    ]}


def search_draft(reference, pattern, filters):
    return {"mode": "single", "status": "ok", "data_source": "opensearch", "reference_used": reference,
            "pattern_id": pattern, "explanation": "Find the requested records.",
            "measurement_used": {"type": "raw_metric", "name": "Matching rows", "source_metrics": []},
            "query": {"size": 10, "track_total_hits": True, "query": {"bool": {"filter": filters}}}}


def event_draft():
    return search_draft(EVENT, "slingshot_portstate", [
        {"term": {"Port": PORT}}, {"term": {"PortType": "edge"}}, {"term": {"PortState": "LinkDown"}},
        {"range": {"EventTimestamp": {"gte": AT, "lte": AT}}},
    ])


def job_draft(node=NODE):
    return search_draft(JOB, "slurm_jobs", [
        {"term": {"geoname": node}}, {"range": {"start_time": {"lte": AT}}}, {"range": {"end_time": {"gt": AT}}},
    ])


def metric_draft():
    return {"mode": "single", "status": "ok", "data_source": "prometheus", "reference_used": METRIC,
            "measurement_used": {"type": "raw_metric", "name": METRIC_NAME, "source_metrics": []},
            "query_type": "range", "query": f'{METRIC_NAME}{{location="{PORT}"}} > 75',
            "time_range": {"from": f"{AT}-5m", "to": AT, "step": "15s"},
            "explanation": "Read congestion above the exercise threshold."}


def event_row(neighbor=NODE + "h0"):
    return {"Port": PORT, "PortType": "edge", "PortState": "LinkDown", "Neighbor": neighbor,
            "EventTimestamp": AT, "@timestamp": "2026-12-13T13:02:34Z"}


@pytest.fixture
def run(monkeypatch, os_field_cache, skill_index, settings):
    settings = settings.model_copy(update={"dependent_query_resolution_enabled": True})
    catalog = apply_rules(load_catalog(skill_index.skills_root.parent / "app" / "catalog" / "catalog.json"))

    def execute(replies, rows, question=QUESTION):
        calls, queries = [], []
        job = {"geoname": NODE, "job_id": "38646", "server_name": "training-wlm",
               "start_time": "2026-12-13T12:00:00Z", "end_time": "2026-12-13T14:00:00Z"}
        iterator = iter(replies)

        def model(**kwargs):
            calls.append(kwargs["prompt"])
            return SimpleNamespace(parsed=next(iterator))

        def search(_, index, body, **kwargs):
            queries.append((index, body))
            docs = rows if index == "slingshot_portstate" else [job, job]
            raw = {"hits": {"total": {"value": len(docs), "relation": "eq"},
                            "hits": [{"_source": row} for row in docs]}}
            return opensearch_client.ExecutionOutcome("success" if docs else "empty_result", raw_body=raw)

        def prometheus(_, query, start, end, step, **kwargs):
            queries.append(("prometheus", query, start, end, step))
            return prometheus_client.ExecutionOutcome("success", raw_data={"resultType": "matrix", "result": [
                {"metric": {"location": PORT}, "values": [[end.timestamp() - 60, "100"]]},
            ]})

        monkeypatch.setattr(pipeline.llm_client, "call_llm_json", model)
        monkeypatch.setattr(opensearch_client, "search", search)
        monkeypatch.setattr(prometheus_client, "query_range", prometheus)
        monkeypatch.setattr(label_discovery, "discover_label_details_for_metrics", lambda *a, **kw: {
            METRIC_NAME: label_discovery.LabelDetails(keys=["location"], values={}),
        })
        response = asyncio.run(pipeline.run_pipeline(question, skill_index, settings, catalog=catalog))
        return response, calls, queries

    return execute


def test_generator_gets_one_ask_at_a_time_and_searches_both_backends(run):
    result, calls, queries = run([route(), event_draft(), metric_draft(), job_draft()], [event_row()])
    assert len(calls) == 4
    assert [query[0] for query in queries] == ["slingshot_portstate", "slurm_jobs-*", "prometheus"]
    assert queries[0][1]["query"] == event_draft()["query"]["query"]
    assert queries[1][1]["query"] == job_draft()["query"]["query"]
    assert queries[2][1:] == (metric_draft()["query"], datetime(2026, 12, 13, 12, 55, 34, tzinfo=timezone.utc),
                               datetime(2026, 12, 13, 13, 0, 34, tzinfo=timezone.utc), 15)
    assert '"Neighbor": "x1000c1s0b0n1h0"' in calls[3]
    assert "neighbor-to-job-geoname" in calls[3]
    assert f'"EventTimestamp": "{AT}"' in calls[3]
    assert result["results"][1]["execution"]["hit_count"] == 1
    assert result["results"][2]["execution"]["series"][0]["points"][0]["value"] == 100


def test_cross_backend_parent_is_allowed_only_with_its_matching_link(skills_root, run):
    routed = route(linked_metric=True)
    matched = routed["matched_references"]
    assert pipeline._extract_dependency_plan(matched) is None
    assert pipeline._extract_dependency_plan(matched, query_provenance.load_source_links(skills_root)) is not None
    _, calls, queries = run([routed, event_draft(), job_draft(), metric_draft()], [event_row()])
    assert [query[0] for query in queries] == ["slingshot_portstate", "slurm_jobs-*", "prometheus"]
    assert "port-to-congestion-location" in calls[-1]
    assert f'"Port": "{PORT}"' in calls[-1]


def test_zero_events_stop_the_job_query_but_allow_independent_telemetry(run):
    result, calls, queries = run([route(), event_draft(), metric_draft()], [])
    assert len(calls) == 3
    assert [query[0] for query in queries] == ["slingshot_portstate", "prometheus"]
    assert result["results"][0]["execution"]["execution_status"] == "empty_result"
    assert "found no matching" in result["results"][1]["explanation"]
    assert "execution" not in result["results"][1]


def test_multiple_events_offer_at_most_five_candidates_and_stop_dependents(run):
    result, calls, queries = run([route(), event_draft(), metric_draft()], [event_row(f"{NODE}h{i}") for i in range(7)])
    assert len(calls) == 3
    assert [query[0] for query in queries] == ["slingshot_portstate"]
    request = result["results"][1]
    assert (request["status"], request["reason"]) == ("declined", "parameter_requires_clarification")
    assert len(request["candidates"]) == 5
    assert request["candidates"][0]["timestamp"] == AT
    assert request["candidates"][0]["fields"]["Neighbor"] == NODE + "h0"


def test_unknown_time_requires_clarification_before_any_execution(run):
    routed = route()
    routed["matched_references"][0]["ask"] = "Find the edge event yesterday."
    draft = {"mode": "single", "status": "declined", "reason": "parameter_requires_clarification",
             "explanation": "Please provide the exact UTC timestamp.", "reference_used": EVENT,
             "clarification": "What was the exact UTC timestamp?"}
    result, calls, queries = run([routed, draft], [], question="Which jobs were running when the edge went down yesterday?")
    assert not queries and len(calls) == 2
    assert "exact UTC timestamp" in result["results"][0]["explanation"]


def test_invented_job_join_gets_one_repair_and_never_reaches_opensearch(run):
    incorrect = job_draft("invented-node")
    result, calls, queries = run([route(), event_draft(), metric_draft(), incorrect, incorrect], [event_row()])
    assert len(calls) == 5 and "Your previous answer was rejected by the validator" in calls[-1]
    assert [query[0] for query in queries] == ["slingshot_portstate", "prometheus"]
    failure = result["results"][1]["execution"]
    assert failure["execution_status"] == "endpoint_error" and failure["endpoint"] is None
