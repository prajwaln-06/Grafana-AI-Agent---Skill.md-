import asyncio
import json
import shutil
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app import executor, label_discovery, opensearch_client, pipeline, prometheus_client, query_provenance
from app.catalog.loader import load_catalog
from app.catalog.rules import apply_rules
from app.opensearch_catalog import runtime as os_runtime
from app.opensearch_catalog.field_catalog import FieldCatalogCache
from app.opensearch_catalog.registry import DEFAULT_REGISTRY_PATH
from app.skill_index import SkillIndex


EVENT = "references/opensearch-logs/slingshot-portstate.md"
JOB = "references/opensearch-logs/slurm-jobs.md"
METRIC = "references/slingshot/congestion.md"
AT = "2026-12-13T13:00:34Z"
PORT = "x1000c4r1j24p1"
NODE = "x1000c4s0b0n0"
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

    def execute(replies, rows, question=QUESTION, sample=100):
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
            assert query == metric_draft()["query"]
            series = [{"metric": {"location": PORT}, "values": [[end.timestamp() - 60, str(sample)]]}] if sample > 75 else []
            return prometheus_client.ExecutionOutcome("success", raw_data={"resultType": "matrix", "result": series})

        monkeypatch.setattr(pipeline.llm_client, "call_llm_json", model)
        monkeypatch.setattr(opensearch_client, "search", search)
        monkeypatch.setattr(prometheus_client, "query_range", prometheus)
        monkeypatch.setattr(label_discovery, "discover_label_details_for_metrics", lambda *a, **kw: {
            METRIC_NAME: label_discovery.LabelDetails(),
        })
        monkeypatch.setattr(label_discovery, "discover_retained_label_details", lambda _, metric: (
            label_discovery.LabelDetails(keys=["location"], values={"location": [PORT]}) if metric == METRIC_NAME else None
        ))
        response = asyncio.run(pipeline.run_pipeline(question, skill_index, settings, catalog=catalog))
        return response, calls, queries

    return execute


def test_generator_gets_one_ask_at_a_time_and_searches_both_backends(run, skill_index):
    result, calls, queries = run([route(), event_draft(), metric_draft(), job_draft()], [event_row()])
    assert len(calls) == 4
    assert [query[0] for query in queries] == ["slingshot_portstate", "slurm_jobs-*", "prometheus"]
    assert queries[0][1]["query"] == event_draft()["query"]["query"]
    assert queries[1][1]["query"] == job_draft()["query"]["query"]
    assert queries[2][1:] == (metric_draft()["query"], datetime(2026, 12, 13, 12, 55, 34, tzinfo=timezone.utc),
                               datetime(2026, 12, 13, 13, 0, 34, tzinfo=timezone.utc), 15)
    assert f'"Neighbor": "{NODE}h0"' in calls[3]
    assert "neighbor-to-job-geoname" in calls[3]
    assert f'"EventTimestamp": "{AT}"' in calls[3]
    assert QUESTION in calls[2] and "location" in calls[2]
    assert result["results"][1]["execution"]["hit_count"] == 1
    assert result["results"][2]["execution"]["series"][0]["points"][0]["value"] == 100
    assert result["synthesis"] is None
    for i, (step, expected) in enumerate(zip(result["results"], route()["matched_references"], strict=True), 1):
        assert step["intent_id"] == f"intent_{i}" and step["ask"] == expected["ask"]
        assert step["reference_used"] == expected["reference_path"] and step["depends_on"] == (["intent_1"] if i == 2 else [])
        assert step["execution_status"] == "success" and step["executed"] is True
        assert step["interpretation"] == skill_index.read_reference(step["reference_used"]).split("## Interpretation\n")[1]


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
    dependent = result["results"][1]
    assert "found no matching" in dependent["explanation"]
    assert (dependent["status"], dependent["reason"]) == ("declined", "dependency_not_satisfied")
    assert dependent["execution_status"] == "not_executed" and not dependent["executed"]
    assert "execution" not in dependent


def test_multiple_events_offer_at_most_five_candidates_and_stop_dependents(run):
    result, calls, queries = run([route(), event_draft(), metric_draft()], [event_row(f"{NODE}h{i}") for i in range(7)])
    assert len(calls) == 3
    assert [query[0] for query in queries] == ["slingshot_portstate"]
    request = result["results"][1]
    assert (request["status"], request["reason"]) == ("declined", "parameter_requires_clarification")
    assert len(request["candidates"]) == 5
    assert request["candidates"][0]["timestamp"] == AT
    assert request["candidates"][0]["fields"]["Neighbor"] == NODE + "h0"
    unrun = result["results"][2]
    assert unrun["query"] == metric_draft()["query"]
    assert unrun["executed"] is False and unrun["execution_status"] == "not_executed"
    assert "execution" not in unrun


def test_unknown_time_requires_clarification_before_any_execution(run):
    routed = route()
    routed["matched_references"][0]["ask"] = "Find the edge event yesterday."
    draft = {"mode": "single", "status": "declined", "reason": "parameter_requires_clarification",
             "explanation": "Please provide the exact UTC timestamp.", "reference_used": EVENT,
             "clarification": "What was the exact UTC timestamp?"}
    result, calls, queries = run([routed, draft], [], question="Which jobs were running when the edge went down yesterday?")
    assert not queries and len(calls) == 2
    assert "exact UTC timestamp" in result["results"][0]["explanation"]


@pytest.mark.parametrize("when, lower, upper", [
    ("yesterday", "2025-02-12T00:00:00Z", "2025-02-12T23:59:59Z"),
    ("last night", "now-1d/d", "now-1d/d"),
    ("this morning", "now/d", "now"),
    ("last hour", "now-1h", "now"),
])
def test_untrusted_prerequisite_time_repairs_once_then_clarifies(run, when, lower, upper):
    routed = route()
    # The Router's paraphrase is model output, too.
    routed["matched_references"][0]["ask"] = f"Find the event between {lower} and {upper}."
    draft = event_draft()
    draft["query"]["query"]["bool"]["filter"][-1] = {"range": {"EventTimestamp": {"gte": lower, "lte": upper}}}
    question = f"Which jobs were running when the edge link went down {when}?"
    result, calls, queries = run([routed, draft, draft], [], question=question)
    assert not queries and len(calls) == 3
    assert "Your previous answer was rejected" in calls[-1]
    step = result["results"][0]
    assert step["reason"] == "parameter_requires_clarification" and step["query"] is None
    assert "exact UTC instant" in step["clarification"] and not step["executed"]


def test_prerequisite_can_use_a_supplied_exact_interval(run):
    start = "2026-12-13T12:55:34Z"
    end = "2026-12-13T13:05:34Z"
    draft = event_draft()
    draft["query"]["query"]["bool"]["filter"][-1] = {"range": {"EventTimestamp": {"gte": start, "lte": end}}}
    routed = route()
    routed["matched_references"].pop()
    result, _, queries = run([routed, draft, job_draft()], [event_row()],
                             question=f"Find the event and jobs between {start} and {end}.")
    assert len(queries) == 2 and all(step["executed"] for step in result["results"])


def test_missing_prerequisite_time_is_a_clarification_when_generator_returns_unmapped(run):
    draft = {"mode": "single", "status": "unmapped", "explanation": "The event time is required."}
    result, calls, queries = run([route(), draft], [], question="Which jobs were running during the outage yesterday?")
    assert not queries and len(calls) == 2
    step = result["results"][0]
    assert step["reason"] == "parameter_requires_clarification" and "exact UTC" in step["clarification"]


def test_standalone_controller_log_query_still_uses_yesterday_date_math(run, settings):
    ref = "references/opensearch-logs/controller-log.md"
    routed = {"matched_references": [{"reference_path": ref, "data_source": "opensearch"}]}
    draft = search_draft(ref, "controller_log", [{"range": {"@timestamp": {"gte": "now-1d/d", "lte": "now-1d/d"}}}])
    result, _, queries = run([routed, draft], [], question="Which controller logs were reported yesterday?")
    executed = executor.execute_contract(result, settings)
    assert executed["execution"]["execution_status"] == "success"
    assert queries[0][1]["query"] == draft["query"]["query"]


def test_invented_job_join_gets_one_repair_and_never_reaches_opensearch(run):
    incorrect = job_draft("invented-node")
    result, calls, queries = run([route(), event_draft(), metric_draft(), incorrect, incorrect], [event_row()])
    assert len(calls) == 5 and "Your previous answer was rejected by the validator" in calls[-1]
    assert [query[0] for query in queries] == ["slingshot_portstate", "prometheus"]
    failure = result["results"][1]["execution"]
    assert failure["execution_status"] == "endpoint_error" and failure["endpoint"] is None
    assert result["results"][1]["executed"] is False


def test_threshold_boundary_is_an_executed_empty_result_with_interpretation(run):
    response, _, _ = run([route(), event_draft(), metric_draft(), job_draft()], [event_row()], sample=75)
    step = response["results"][2]
    assert step["executed"] is True and step["execution_status"] == "empty_result"
    assert step["execution"]["series"] == []
    assert "no sample above 75" in step["interpretation"]
    assert "Data availability remains unknown" in step["interpretation"]


def test_metric_without_a_reference_stays_unmapped(run):
    response, calls, queries = run([{"matched_references": [], "unresolved_topics": [
        {"description": "unregistered imaginary metric"},
    ]}], [], question="Show the unregistered imaginary metric")
    assert response["status"] == "unmapped" and len(calls) == 1 and not queries


def test_replay_of_the_successful_live_model_responses(run, skills_root):
    fixture = skills_root.parent / "tests" / "fixtures" / "generic_correlation_model_replay.json"
    model = json.loads(fixture.read_text(encoding="utf-8"))
    result, calls, queries = run(model, [event_row()])
    assert len(calls) == len(model) == 4
    assert [query[0] for query in queries] == ["slingshot_portstate", "slurm_jobs-*", "prometheus"]
    assert all(step["execution_status"] == "success" and step["executed"] for step in result["results"])
    assert result["results"][2]["time_range"] == {"from": f"{AT}-5m", "to": AT, "step": "15s"}


def test_router_aliases_are_rewritten_even_when_a_model_id_looks_canonical(run):
    routed = route()
    event, jobs, metrics = routed["matched_references"]
    event["intent_id"], jobs["intent_id"], metrics["intent_id"] = "lookup_a", "intent_1", "metric"
    jobs["depends_on"] = ["lookup_a"]
    result, calls, queries = run([routed, event_draft(), metric_draft(), job_draft()], [event_row()])
    assert [entry["intent_id"] for entry in result["results"]] == ["intent_1", "intent_2", "intent_3"]
    assert result["results"][1]["depends_on"] == ["intent_1"]
    assert "Executed parent 'intent_1'" in calls[-1] and len(queries) == 3


def test_data_only_extension_can_join_a_new_index(tmp_path, monkeypatch, skills_root, settings):
    new_skills = tmp_path / "skills"
    shutil.copytree(skills_root, new_skills)
    ref = "references/opensearch-logs/field-notes.md"
    (new_skills / ref).write_text(
        "# Field notes\n\n## Linking from other sources\n\n"
        "The `neighbor-to-field-note` link copies `Neighbor` to `asset`. "
        f"For example, `{NODE}h0` remains `{NODE}h0`.\n\n"
        "## Interpretation\n\nMatching notes describe work recorded for the selected asset.\n", encoding="utf-8")
    skill_md = new_skills / "SKILL.md"
    text = skill_md.read_text(encoding="utf-8")
    before, after = text.split("## 5.", 1)
    row = "| Asset field notes | opensearch | [references/opensearch-logs/field-notes.md](references/opensearch-logs/field-notes.md) |"
    line = next(line for line in before.splitlines() if line.startswith("| Controller"))
    skill_md.write_text(before.replace(line, f"{line}\n{row}") + "## 5." + after, encoding="utf-8")
    link_file = new_skills / "references" / "source-links.json"
    links = json.loads(link_file.read_text(encoding="utf-8"))
    links.append({"id": "neighbor-to-field-note", "from": {"reference": EVENT, "field": "Neighbor"},
                  "to": {"reference": ref, "field": "asset"}, "transform": {"type": "identity"}})
    link_file.write_text(json.dumps(links), encoding="utf-8")

    registry = json.loads(DEFAULT_REGISTRY_PATH.read_text(encoding="utf-8"))
    registry["patterns"].append({
        "pattern_id": "field_notes", "index_pattern": "field_notes-*", "domain_reference": ref,
        "time_field": "captured_at", "max_window": "1d", "enabled": True, "roles": {"entity_asset": ["asset"]},
        "queryable_fields": ["asset", "captured_at"], "groupable_fields": ["asset"],
        "output_projection": ["asset", "captured_at"],
    })
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(registry), encoding="utf-8")
    configured = settings.model_copy(update={"opensearch_registry_path": path, "skills_root": new_skills,
                                             "dependent_query_resolution_enabled": True})
    skill = SkillIndex.load(new_skills, configured.catalog_path)
    assert skill.row_for_path(ref) is not None

    def mapping(index):
        if index == "field_notes-*":
            return {"field_notes-2026.12.13": {"mappings": {"properties": {
                "asset": {"type": "keyword"}, "captured_at": {"type": "date"},
            }}}}
        fixture = skills_root.parent / "tests" / "fixtures" / "opensearch" / "mapping_portstate.json"
        return json.loads(fixture.read_text(encoding="utf-8"))

    field_cache = FieldCatalogCache(mapping, ttl_seconds=60, stale_ttl_seconds=60, max_indices=50,
                                    failure_backoff_seconds=1)
    monkeypatch.setattr(os_runtime, "get_field_cache", lambda settings: field_cache)
    draft = search_draft(ref, "field_notes", [{"term": {"asset": NODE + "h0"}},
                         {"range": {"captured_at": {"gte": AT, "lte": AT}}}])
    planned = {"matched_references": [route()["matched_references"][0], {
        "intent_id": "notes", "data_source": "opensearch", "reference_path": ref, "depends_on": ["q1"],
        "ask": "Read field notes for the connected asset at the occurrence time.",
    }]}
    scripted = iter([planned, event_draft(), draft])
    prompts, queries = [], []

    def model(**kwargs):
        prompts.append(kwargs["prompt"])
        return SimpleNamespace(parsed=next(scripted))

    def search(_, index, query, **kwargs):
        queries.append(index)
        row = event_row() if index == "slingshot_portstate" else {"asset": NODE + "h0", "captured_at": AT}
        return opensearch_client.ExecutionOutcome("success", raw_body={
            "hits": {"total": {"value": 1, "relation": "eq"}, "hits": [{"_source": row}]},
        })

    monkeypatch.setattr(pipeline.llm_client, "call_llm_json", model)
    monkeypatch.setattr(opensearch_client, "search", search)
    question = f"Find the edge event for {PORT} at {AT} and read field notes for the connected asset."
    result = asyncio.run(pipeline.run_pipeline(question, skill, configured))
    assert queries == ["slingshot_portstate", "field_notes-*"]
    assert "neighbor-to-field-note" in prompts[-1]
    assert result["results"][1]["executed"] is True
    assert result["results"][1]["execution"]["hits"][0]["fields"]["asset"] == NODE + "h0"
