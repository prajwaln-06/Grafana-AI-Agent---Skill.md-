"""Exercise the real correlation pipeline and API with fixture model and source responses."""
import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from app import agent as agent_mod, llm_client, pipeline
from app.event_correlation import TopologyFixture
from app.event_correlation import service
from app.event_correlation.query_generation import QueryGenerator
from app.event_correlation.search import strip_url_credentials
from app.skill_index import RoutingRow, SkillIndex
from tests.event_correlation_fixtures import (
    MAPPING_ROW, METRIC_SAMPLE, adapter, event, fixture_route, fixture_source_query, job, metric_adapter,
)

Q = "Which jobs were affected by the Slingshot LinkDown at 2026-07-21T18:15:00Z?"


# ---- routing ----------------------------------------------------------------------------

@pytest.mark.parametrize("question", [
    "Investigate Slingshot LinkDown at 2026-07-21T18:15:00Z",
    "investigate slingshot link down 2026-07-21T18:15:00Z",
    "Investigate SLINGSHOT link-down event, port x1000c1r3j100p0",
    "what jobs were affected by slingshot linkdown events",
])
def test_explicit_slingshot_linkdown_questions_are_routed(agent, question):
    result = agent.ask(question)[0]["result"]
    assert result["mode"] == service.MODE
    assert agent.model_stages[0] == "router"


def test_one_timestamp_is_an_exact_instant_and_two_are_an_inclusive_window():
    one = service.literal_constraints(Q)
    assert (one.window_start, one.window_end, one.problem_code) == ("2026-07-21T18:15:00Z",) * 2 + (None,)
    two = service.literal_constraints("Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Z")
    assert (two.window_start, two.window_end) == ("2026-07-21T18:00:00Z", "2026-07-21T19:00:00Z")


@pytest.mark.parametrize("question,code", [
    ("Investigate Slingshot LinkDown yesterday", "time_required"),
    ("Investigate Slingshot LinkDown at 2026-07-21 18:15", "unsupported_timestamp"),
    ("Investigate Slingshot LinkDown at 2026-07-21T18:15:00+02:00", "unsupported_timestamp"),   # only Z timestamps are accepted
    ("Investigate Slingshot LinkDown 2026-07-21T18:00:00Z 2026-07-21T18:10:00Z 2026-07-21T18:20:00Z", "too_many_timestamps"),
    ("Investigate Slingshot LinkDown from 2026-07-21T19:00:00Z to 2026-07-21T18:00:00Z", "window_inverted"),
    ("Investigate Slingshot LinkDown at 2026-13-45T25:61:00Z", "invalid_timestamp"),
])
def test_a_missing_or_unusable_time_is_never_guessed(question, code):
    intent = service.literal_constraints(question)
    assert intent.problem_code == code and intent.window_start is None
    assert "ISO-8601 UTC" in intent.problem


MIXED = [
    # a supported timestamp next to an unsupported one must never become a single-timestamp query
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00+02:00",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00-0530",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00+02",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:0Z",          # malformed
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00Z",            # no seconds
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00z",         # lowercase z
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00.1234567Z", # >6 fractional digits
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Zulu",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21 19:00:00",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21 19:00:00 UTC",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026/07/21",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 19:00",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 19:00:00Z",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 20260721T190000Z",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 1721585700",
    "Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 1721585700123",
    "Investigate Slingshot LinkDown between 2026-07-21T19:00:00+02:00 and 2026-07-21T18:00:00Z",   # unsupported first
    "Investigate Slingshot LinkDown 2026-07-21T18:00:00Z 2026-07-21T18:30:00Z 2026-07-21T19:00:00+02:00",  # 3rd unsupported
]


@pytest.mark.parametrize("question", MIXED)
def test_a_timestamp_like_token_that_is_not_supported_is_rejected_not_dropped(question):
    intent = service.literal_constraints(question)
    assert intent.problem_code == "unsupported_timestamp"
    assert intent.window_start is None and intent.window_end is None
    assert "no time zone is assumed" in intent.problem


@pytest.mark.parametrize("question,expected", [
    ("Investigate Slingshot LinkDown at 2026-07-21T18:15:00Z", ("2026-07-21T18:15:00Z",) * 2),
    ("Investigate Slingshot LinkDown at 2026-07-21T18:15:00.123456Z.", ("2026-07-21T18:15:00.123456Z",) * 2),
    ("Investigate Slingshot LinkDown (2026-07-21T18:15:00Z), port x1000c1r3j100p0 job 38646", ("2026-07-21T18:15:00Z",) * 2),
    ("Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Z",
     ("2026-07-21T18:00:00Z", "2026-07-21T19:00:00Z")),
    ("Investigate Slingshot LinkDown from 2026-07-21T18:00:00Z to 2026-07-21T18:00:00Z",
     ("2026-07-21T18:00:00Z", "2026-07-21T18:00:00Z")),
])
def test_supported_timestamps_still_parse_unchanged(question, expected):
    i = service.literal_constraints(question)
    assert i.problem_code is None and (i.window_start, i.window_end) == expected


@pytest.mark.parametrize("label", ["job", "Job", "job_id", "job-id", "job id", "jobid", "job_id:", "job_id=", "job #"])
@pytest.mark.parametrize("number", ["1721585700", "1721585700123"])         # 10 and 13 digits
def test_a_labelled_job_id_is_not_an_epoch_timestamp(label, number):
    i = service.literal_constraints(f"Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z for {label} {number}")
    assert i.problem_code is None and i.window_start == i.window_end == "2026-07-21T18:00:00Z"


@pytest.mark.parametrize("number", ["1721585700", "1721585700123", "1721585700.123"])
def test_a_standalone_epoch_timestamp_is_still_rejected(number):
    for q in (f"Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z and {number}", f"Investigate Slingshot LinkDown {number}",
              f"Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z for job 38646 and {number}"):
        assert service.literal_constraints(q).problem_code == "unsupported_timestamp", q


@pytest.mark.parametrize("question", [
    "Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z, job 1721585700 and 2026-07-21T19:00:00+02:00",   # job id + offset
    "Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z, job 2026-07-21T19:00:00+02:00",   # a label never excuses a timestamp
    "Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z, job 2026-07-21",
    "Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z, job 19:00",
    "Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z, job 1721585700.5",                # not a plain integer id
    "Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z, jobs 1721585700",                 # only an explicit job label
    "Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z, node 1721585700",
    "Investigate Slingshot LinkDown at 2026-07-21T18:00:00Z, job 38646 1721585700",            # label covers only the next token
])
def test_a_job_label_does_not_excuse_other_timestamp_like_tokens(question):
    assert service.literal_constraints(question).problem_code == "unsupported_timestamp"


def test_labelled_job_ids_end_to_end_run_the_workflow(agent):
    r = agent.ask("Investigate Slingshot LinkDown at 2026-07-21T18:15:00Z for job 1721585700123")[0]["result"]
    assert r["status"] == "completed" and len(agent.search.searches) > 0


def test_identifiers_with_digits_are_not_mistaken_for_timestamps():
    i = service.literal_constraints("Investigate Slingshot LinkDown 2026-07-21T18:15:00Z port x1000c1r3j100p0 neighbor x1000c1s0b0n1h0 job 38646")
    assert i.problem_code is None and i.port == "x1000c1r3j100p0"


@pytest.mark.parametrize("question", MIXED + ["Investigate Slingshot LinkDown yesterday", "Investigate Slingshot LinkDown at 2026-13-45T25:61:00Z"])
def test_unusable_time_gives_needs_input_and_zero_source_calls(agent, question):
    payload, _ = agent.ask(question)
    r = payload["result"]
    assert r["status"] == "needs_input" and r["execution"]["execution_status"] == "not_executed"
    assert r["execution"]["queries"] == [] and r["event_correlation"] is None
    assert agent.search.searches == [] and agent.metric.queries == [] and agent.pipeline_questions == []


def test_unusable_time_never_even_constructs_the_source_clients(monkeypatch, on):
    a = Agent(monkeypatch, on)
    def boom(_s):
        raise AssertionError("source client constructed")
    monkeypatch.setattr(service, "ClientSearchPort", boom)
    monkeypatch.setattr(service, "PrometheusClientPort", boom)
    r = a.ask(MIXED[0])[0]["result"]
    assert (r["status"], r["reason"]) == ("needs_input", "unsupported_timestamp")


def test_port_and_neighbor_are_taken_only_when_labelled_and_look_like_identifiers():
    i = service.literal_constraints(f"{Q} port x1000c1r3j100p0 neighbor: x1000c1s0b0n1h0")
    assert (i.port, i.neighbor) == ("x1000c1r3j100p0", "x1000c1s0b0n1h0")
    j = service.literal_constraints("Investigate Slingshot LinkDown port state at 2026-07-21T18:15:00Z")
    assert (j.port, j.neighbor) == (None, None)


# ---- agent harness ----------------------------------------------------------------------

@pytest.fixture()
def topology_file(tmp_path):
    p = tmp_path / "topology.json"
    p.write_text(json.dumps([MAPPING_ROW]), encoding="utf-8")
    return str(p)


@pytest.fixture()
def on(settings, topology_file):
    return settings.model_copy(update={"event_correlation_enabled": True,
                                       "event_correlation_topology_path": topology_file,
                                       "event_correlation_opensearch_cluster": "training-cluster",
                                       "event_correlation_prometheus_cluster": "training-cluster"})


class Agent:
    def __init__(self, monkeypatch, settings, docs=None, samples=None):
        self.settings = settings
        self.pipeline_questions, self.executed = [], []
        self.model_stages = []
        self.router_override = None
        self.rewrite_query = None
        self.search = adapter([event(), job()] if docs is None else docs)
        self.metric = metric_adapter([METRIC_SAMPLE] if samples is None else samples)
        monkeypatch.setattr(agent_mod, "get_settings", lambda: self.settings)
        skills = SkillIndex.load(settings.skills_root, settings.catalog_path)
        skills.routing_rows.append(RoutingRow("Legacy route fixture", (service.MODE,), service.REFERENCE))
        monkeypatch.setattr(agent_mod.ObservabilityQueryBuilderAgent, "_get_skill_index_or_reload", lambda _s: skills)
        monkeypatch.setattr(llm_client, "call_llm_json", self.model)
        monkeypatch.setattr(service, "ClientSearchPort", lambda _settings, trace: service.TracedSearchAdapter(self.search, trace))
        monkeypatch.setattr(service, "PrometheusClientPort", lambda _settings, trace: service.TracedMetricAdapter(self.metric, trace))

        async def fake_pipeline(question, skill_index, settings, context=None, catalog=None):
            output = context.routed_output if context else None
            if settings.event_correlation_enabled and (
                service.MODE in (output or {}) or not (
                    settings.opensearch_result_cache_enabled or settings.opensearch_query_plan_cache_enabled
                )
            ) and not context.previous_question:
                return await pipeline.run_pipeline(question, skill_index, settings, context=context, catalog=catalog)
            self.pipeline_questions.append(question)
            return {"status": "ambiguous_metric", "question": "which metric?"}

        monkeypatch.setattr(agent_mod, "run_pipeline", fake_pipeline)

        def fake_execute(contract, settings):
            self.executed.append(contract)
            return {"mode": "single", "execution": {"execution_status": "success"}}

        monkeypatch.setattr(agent_mod.executor, "execute_contract", fake_execute)

    def model(self, prompt, system_instruction, **_kwargs):
        if prompt.startswith("Stage: "):
            stage = prompt.splitlines()[0].removeprefix("Stage: ")
            self.model_stages.append(stage)
            facts = json.loads(prompt.rsplit("\nValidated inputs:\n", 1)[1])
            draft = fixture_source_query(stage, facts)
            if self.rewrite_query:
                draft = self.rewrite_query(stage, facts, draft, prompt)
            return llm_client.LLMResponse("", draft)

        self.model_stages.append("router")
        question = prompt.rsplit("User question: ", 1)[-1].strip()
        if self.router_override is not None:
            route = self.router_override
        elif self.settings.event_correlation_enabled and (
            re.search(r"slingshot link[ -]?down", question, re.IGNORECASE)
            and re.search(r"^(investigate|which jobs|what jobs)", question, re.IGNORECASE)
            or question.startswith("Slingshot LinkDown on port")
        ):
            route = fixture_route(service.literal_constraints(question))
        else:
            route = {"matched_references": []}
        return llm_client.LLMResponse("", route)

    def ask(self, question, state=None):
        ctx = SimpleNamespace(user_content=SimpleNamespace(parts=[SimpleNamespace(text=question)]),
                              session=SimpleNamespace(state=state or {}, user_id="u1", id="s1"),
                              invocation_id="inv", app_name="app")

        async def collect():
            return [e async for e in agent_mod.root_agent._run_async_impl(ctx)]

        events = asyncio.run(collect())
        assert len(events) == 1
        return json.loads(events[0].content.parts[0].text), events[0]


@pytest.fixture()
def agent(monkeypatch, on):
    return Agent(monkeypatch, on)


# ---- end to end -------------------------------------------------------------------------

def test_end_to_end_success_through_the_agent(agent, monkeypatch):
    def old_builder(*_args, **_kwargs):
        pytest.fail("A live Generator draft must not depend on a programmatically built query")

    for module, builder in (("event_query", "build_event_query"), ("job_query", "build_job_query"),
                            ("metric_query", "build_metric_query")):
        monkeypatch.setattr(f"app.event_correlation.{module}.{builder}", old_builder)
    payload, _ = agent.ask(Q)
    r = payload["result"]
    assert payload["session_id"] is None and agent.pipeline_questions == [] and agent.executed == []
    assert agent.model_stages == ["router", "event_query", "job_query", "metric_query"]
    assert (r["mode"], r["status"]) == ("event_correlation", "completed")
    assert r["routing"]["data_source"] == "event_correlation"
    assert r["routing"]["reference_path"] == "references/event-correlation.md"
    assert r["routing"]["inputs"] == {"window_start": AT, "window_end": AT}
    assert r["routing"]["plan"]["metric_query"]["data_source"] == "prometheus"
    assert r["execution"]["execution_status"] == "success" and "error" not in r["execution"]
    c = r["event_correlation"]
    assert c["status"] == "completed" and c["findings_presented"] is True
    assert c["assessment"]["text"].startswith("Potentially affected")
    assert c["jobs"][0]["identity"]["job_id"] == "38646" and c["metric"]["series"]
    stages = [q["stage"] for q in r["execution"]["queries"]]
    assert len(stages) == len(c["generated_queries"]) == len(agent.search.searches) + len(agent.metric.queries)
    assert all(q["executed"] for q in r["execution"]["queries"])
    assert "Potentially affected; performance impact is not established." in r["text"]


@pytest.mark.parametrize("stage", ["job_query", "metric_query"])
def test_router_plan_decides_which_source_queries_run(agent, stage):
    agent.router_override = fixture_route(service.Intent(AT, AT), stages=("event_query", stage))
    result, _ = agent.ask(Q)
    response = result["result"]
    assert response["status"] == "completed"
    assert agent.model_stages == ["router", "event_query", stage]
    assert [item["stage"] for item in response["execution"]["queries"]] == ["event_query", stage]
    assert bool(response["event_correlation"]["topology"]) == (stage == "job_query")


def test_paraphrased_correlation_is_routed_before_generic_caches(agent, monkeypatch):
    agent.router_override = fixture_route(service.Intent(AT, AT, port=PORT))

    def unexpected_cache(*_args):
        pytest.fail("a correlation should not read the generic cache")

    monkeypatch.setattr(agent_mod.os_runtime, "lookup_cached_result", unexpected_cache)
    monkeypatch.setattr(agent_mod.os_runtime, "lookup_cached_plan", unexpected_cache)
    result, _ = agent.ask(f"When the Slingshot edge link on port {PORT} went down at {AT}, "
                          "which Slurm jobs were running, and was the port congested?")
    assert result["result"]["status"] == "completed"
    assert agent.model_stages == ["router", "event_query", "job_query", "metric_query"]


def test_router_cannot_drop_an_explicit_event_selector(agent):
    agent.router_override = fixture_route(service.Intent(AT, AT))
    result = agent.ask(f"Investigate Slingshot LinkDown on port {PORT} at {AT}")[0]["result"]
    assert (result["status"], result["reason"]) == ("needs_clarification", "ambiguous_selector")
    assert agent.search.mapping_requests == agent.search.searches == agent.metric.queries == []


def test_an_ordinary_opensearch_query_can_still_hit_its_cache_after_routing(agent, monkeypatch):
    agent.router_override = {"matched_references": [{
        "reference_path": "references/opensearch-logs/controller-log.md", "data_source": "opensearch"}]}
    cached = {"mode": "single", "status": "ok", "execution": {"execution_status": "success"}}
    monkeypatch.setattr(agent_mod.os_runtime, "lookup_cached_result", lambda *_args: cached)

    payload, _ = agent.ask("List controller logs from the last hour.")

    assert payload["result"] == cached
    assert agent.model_stages == ["router"] and agent.pipeline_questions == agent.executed == []


def test_router_gate_stops_correlation_even_if_a_route_was_returned(agent):
    agent.router_override = {
        **fixture_route(service.Intent(AT, AT)),
        "gate_stop": {"status": "out_of_scope_action", "requested_action": "restart the switch",
                      "explanation": "Restarting the switch requires a write action."},
    }
    agent.ask(f"Investigate Slingshot LinkDown at {AT} and restart the switch.")
    assert agent.executed[0]["status"] == "out_of_scope_action"
    assert agent.search.mapping_requests == agent.search.searches == agent.metric.queries == []


@pytest.mark.parametrize("bad_stage, expected_searches", [("event_query", 0), ("job_query", 1), ("metric_query", 2)])
def test_invalid_model_queries_are_repaired_once_then_blocked(agent, bad_stage, expected_searches):
    repair_prompts = []

    def rewrite(stage, facts, draft, prompt):
        if stage != bad_stage:
            return draft
        repair_prompts.append(prompt)
        if stage == "event_query":
            draft["query"]["query"]["bool"]["filter"].pop()
        elif stage == "job_query":
            end_field = facts["fields"]["range"]["end_time"]
            draft["query"]["query"]["bool"]["filter"][-1] = {"range": {end_field: {"gte": facts["event_time"]}}}
        else:
            draft["query"] = draft["query"].replace(PORT, "other-port")
        return draft

    agent.rewrite_query = rewrite
    result = agent.ask(f"Investigate Slingshot LinkDown on port {PORT} at {AT}")[0]["result"]
    assert result["status"] == "stage_failed"
    assert result["event_correlation"]["failure"]["code"] == "query_validation_failed"
    assert result["event_correlation"]["failure"]["stage"] == bad_stage
    assert not result["event_correlation"]["findings_presented"]
    assert len(repair_prompts) == 2 and "Validator rejected" in repair_prompts[1]
    assert len(agent.search.searches) == expected_searches and agent.metric.queries == []


def test_repaired_query_executes_exactly_as_generated(agent):
    accepted = []

    def rewrite(stage, facts, draft, prompt):
        if stage == "event_query":
            if "Validator rejected" not in prompt:
                return {"query": {"bad": "body"}}
            date_field = facts["fields"]["range"]["EventTimestamp"]
            draft["query"]["sort"] = [{date_field: {"order": "desc"}}]
            draft["query"]["_source"].reverse()
            accepted.append(draft["query"])
        elif stage == "metric_query":
            draft["query"] = draft["query"].replace('{location=', '{ location = ')
        return draft

    agent.rewrite_query = rewrite
    result = agent.ask(Q)[0]["result"]
    assert result["status"] == "completed"
    assert len(accepted) == 1
    assert result["event_correlation"]["generated_queries"][0]["query"] == accepted[0] == agent.search.searches[0][1]
    assert "{ location = " in agent.metric.queries[0][0]


def test_end_to_end_uses_independently_configured_cluster_and_source_samples(monkeypatch, on):
    a = Agent(monkeypatch, on)
    payload, _ = a.ask(Q)
    result = payload["result"]
    assert result["status"] == "completed"
    assert all(s["basis"] == "operator_assertion" and not s["backend_observed"]
               for s in result["dataset_scope"]["sources"].values())
    assert len(a.metric.queries) == 1 and a.metric.queries[0][0].endswith("[5m2ms]")


def test_end_to_end_no_event_is_a_valid_empty_result_not_a_failure(monkeypatch, on):
    a = Agent(monkeypatch, on, docs=[])
    r = a.ask(Q)[0]["result"]
    assert r["status"] == "no_event" and r["execution"]["execution_status"] == "empty_result"
    assert r["event_correlation"]["findings_presented"] is False
    assert len(a.metric.queries) == 0           # nothing after the event stage ran


def test_end_to_end_unmapped_neighbor_stops_without_assuming_a_mapping(monkeypatch, on, tmp_path):
    p = tmp_path / "other.json"
    p.write_text(json.dumps([{**MAPPING_ROW, "neighbor": "somebody-else"}]), encoding="utf-8")
    a = Agent(monkeypatch, on.model_copy(update={"event_correlation_topology_path": str(p)}))
    r = a.ask(Q)[0]["result"]
    assert r["status"] == "topology_unresolved" and r["execution"]["execution_status"] == "empty_result"
    assert len(a.metric.queries) == 0 and r["event_correlation"]["findings_presented"] is False


def test_end_to_end_several_events_need_clarification_and_none_is_picked(monkeypatch, on):
    a = Agent(monkeypatch, on, docs=[event("e1"), event("e2", EventTimestamp="2026-07-21T18:16:00Z",
                                                        Port="x1000c1r3j101p0")])
    r = a.ask("Investigate Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Z")[0]["result"]
    assert r["status"] == "needs_clarification" and r["event_correlation"]["findings_presented"] is False
    assert len(a.metric.queries) == 0


def test_end_to_end_source_failure_is_an_error_not_an_empty_result(monkeypatch, on):
    from app import opensearch_client
    a = Agent(monkeypatch, on)
    a.search.search = lambda *_a, **_k: opensearch_client.ExecutionOutcome(status="timeout", error="slow")
    r = a.ask(Q)[0]["result"]
    assert r["status"] == "stage_failed"
    assert r["execution"]["execution_status"] == "timeout" and r["execution"]["error"]
    assert r["event_correlation"]["findings_presented"] is False
    assert len(a.metric.queries) == 0


def test_end_to_end_metric_failure_withholds_findings(monkeypatch, on):
    from app import prometheus_client
    a = Agent(monkeypatch, on)
    a.metric.override = prometheus_client.ExecutionOutcome(status="endpoint_unreachable", error="down")
    r = a.ask(Q)[0]["result"]
    assert r["status"] == "stage_failed" and r["execution"]["execution_status"] == "endpoint_unreachable"
    assert r["event_correlation"]["findings_presented"] is False and r["event_correlation"]["assessment"] is None


def test_unexpected_exception_is_reported_not_raised(monkeypatch, on):
    a = Agent(monkeypatch, on)
    monkeypatch.setattr(service, "run", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom secret")))
    payload, _ = a.ask(Q)
    assert payload == {"error": "The event correlation failed unexpectedly. Please try again."}
    assert a.pipeline_questions == []


def test_timeout_is_reported(monkeypatch, on):
    import time
    a = Agent(monkeypatch, on.model_copy(update={"pipeline_timeout_seconds": 0.05}))
    monkeypatch.setattr(service, "run", lambda *_a, **_k: time.sleep(0.3))
    payload, _ = a.ask(Q)
    assert payload["result"]["reason"] == "timeout" and a.pipeline_questions == []
    assert "may still be running" in payload["result"]["text"]


# ---- requests that cannot start: nothing is queried -------------------------------------

def test_missing_time_asks_and_queries_nothing(agent):
    r = agent.ask("Investigate Slingshot LinkDown yesterday")[0]["result"]
    assert (r["status"], r["reason"]) == ("needs_input", "time_required")
    assert r["execution"] == {"execution_status": "not_executed", "error": r["text"], "queries": []}
    assert agent.search.searches == [] and agent.metric.queries == [] and agent.pipeline_questions == []


def test_missing_topology_configuration_is_explicit_and_queries_nothing(monkeypatch, on):
    a = Agent(monkeypatch, on.model_copy(update={"event_correlation_topology_path": ""}))
    r = a.ask(Q)[0]["result"]
    assert (r["status"], r["reason"]) == ("not_configured", "topology_not_configured")
    assert r["execution"]["queries"] == [] and a.search.searches == [] and a.metric.queries == []


def test_unreadable_topology_file_is_explicit(monkeypatch, on, tmp_path):
    a = Agent(monkeypatch, on.model_copy(update={"event_correlation_topology_path": str(tmp_path / "nope.json")}))
    r = a.ask(Q)[0]["result"]
    assert r["status"] == "not_configured" and "could not be loaded" in r["text"]
    assert a.search.searches == []


# ---- existing behaviour is preserved ----------------------------------------------------

def test_flag_off_by_default_so_the_question_takes_the_normal_pipeline(monkeypatch, settings):
    assert settings.event_correlation_enabled is False
    a = Agent(monkeypatch, settings)
    payload, _ = a.ask(Q)
    assert a.pipeline_questions == [Q]
    assert payload["result"]["status"] == "ambiguous_metric"
    assert a.search.searches == [] and a.metric.queries == []


@pytest.mark.parametrize("question", ["Show CPU usage for node nid033", "Is slingshot healthy?",
                                      "Any LinkDown events today?"])
def test_other_questions_take_the_normal_pipeline_even_when_enabled(agent, question):
    payload, _ = agent.ask(question)
    assert agent.pipeline_questions == [question] and payload["result"]["status"] == "ambiguous_metric"
    assert agent.search.searches == [] and agent.metric.queries == []


def test_ordinary_contracts_still_reach_the_generic_executor_when_enabled(monkeypatch, on):
    a = Agent(monkeypatch, on)

    async def pipeline(question, skill_index, settings, context=None, catalog=None):
        a.pipeline_questions.append(question)
        return {"mode": "single", "data_source": "prometheus", "query": "up"}

    monkeypatch.setattr(agent_mod, "run_pipeline", pipeline)
    payload, _ = a.ask("Is the exporter up?")
    assert a.executed == [{"mode": "single", "data_source": "prometheus", "query": "up"}]
    assert payload["result"]["execution"]["execution_status"] == "success"


def test_a_clarification_answer_is_never_hijacked_by_the_workflow(agent):
    state = {"previous_question": "q", "previous_result": {"status": "ambiguous_metric"}}
    agent.ask(Q, state=state)
    assert agent.pipeline_questions == [Q] and agent.search.searches == []


# ---- redaction / credentials ------------------------------------------------------------

def test_endpoint_credentials_are_stripped():
    assert strip_url_credentials("https://user:pw@host:9200/p?q=1") == "https://host:9200"
    assert strip_url_credentials("http://host:9090") == "http://host:9090"
    assert strip_url_credentials("http://u@host") == "http://host"
    assert "pw" not in strip_url_credentials("http://u:pw@[::1")


def test_service_output_never_contains_credentials(monkeypatch, on):
    a = Agent(monkeypatch, on)
    a.search.endpoint = strip_url_credentials("https://admin:hunter2@os.example:9200")
    text = json.dumps(a.ask(Q)[0])
    assert "hunter2" not in text


def test_topology_fixture_loader_round_trip(topology_file):
    assert isinstance(service.load_topology(SimpleNamespace(event_correlation_topology_path=topology_file)),
                      TopologyFixture)

# ---- independent review reproductions -----------------------------------------------------
PORT = "x1000c1r3j100p0"
SWITCH = "x1000c1r3b0"
AT = "2026-07-21T18:15:00Z"
QUOTED_OTHER = f"Slingshot LinkDown on port 'x1000c1r3j199p0' at {AT}"


@pytest.fixture()
def api(monkeypatch, on):
    from fastapi.testclient import TestClient
    import run_server

    test_agent = Agent(monkeypatch, on)
    monkeypatch.setattr(run_server, "get_settings", lambda: test_agent.settings)
    with TestClient(run_server.app) as client:
        def submit(question):
            key = test_agent.settings.api_key
            return client.post("/api/v1/query", json={"question": question},
                               headers={"X-API-Key": key} if key else {})
        yield test_agent, submit


@pytest.mark.parametrize("form", [f"port {PORT}", f"port '{PORT}'", f'port "{PORT}"'])
def test_api_selected_port_is_in_generated_and_executed_query(api, form):
    a, submit = api
    question = f"Investigate Slingshot LinkDown on {form} at {AT}, switch {SWITCH}"
    assert service.literal_constraints(question).port == PORT
    assert service.literal_constraints(question).switch == SWITCH
    res = submit(question).json()["result"]
    assert res["status"] == "completed"
    expected = [{"term": {"Port": PORT}}, {"term": {"Switch": SWITCH}}]
    generated = res["event_correlation"]["generated_queries"][0]["query"]
    executed = a.search.searches[0][1]
    assert generated == executed
    assert all(x in executed["query"]["bool"]["filter"] for x in expected)
    assert res["event_correlation"]["event"]["Port"] == PORT


def test_api_switch_only_constraint_selects_the_requested_event(api):
    a, submit = api
    result = submit(f"Investigate Slingshot LinkDown at {AT} on switch {SWITCH}").json()["result"]
    assert result["status"] == "completed" and result["event_correlation"]["event"]["Switch"] == SWITCH
    filters = a.search.searches[0][1]["query"]["bool"]["filter"]
    assert {"term": {"Switch": SWITCH}} in filters
    assert not any("Port" in clause.get("term", {}) for clause in filters)


@pytest.mark.parametrize("question,field,selector", [
    (QUOTED_OTHER, "Port", "x1000c1r3j199p0"),
    (f'Investigate Slingshot LinkDown on port "never-matches" at {AT}', "Port", "never-matches"),
    (f"Investigate Slingshot LinkDown on switch x1000c1r3b9 at {AT}", "Switch", "x1000c1r3b9"),
    (f"Investigate Slingshot LinkDown on port {PORT} on switch x1000c1r3b9 at {AT}", "Switch", "x1000c1r3b9"),
])
def test_api_explicit_wrong_selector_cannot_return_the_fixture_event(api, question, field, selector):
    a, submit = api
    result = submit(question).json()["result"]
    assert result["status"] == "no_event" and result["event_correlation"]["event"] is None
    assert len(a.search.searches) == 1 and a.metric.queries == []
    assert {"term": {field: selector}} in a.search.searches[0][1]["query"]["bool"]["filter"]


@pytest.mark.parametrize("selectors", [
    f"on ports {PORT} and x1000c1r3j199p0",
    f"on port {PORT} and port x1000c1r3j199p0",
    f"on switches {SWITCH} or x1000c1r3b9",
    f"on switch {SWITCH} and switch x1000c1r3b9",
    "on ports east, west",
    "on ports east & west",
    "except port x1000c1r3j100p0",
    f"on port '{PORT}",
    f'on port "{PORT} extra"',
    "on port [unknown]",
    "port <unknown>",
    "on port ",
    "on port edge*",
    "on port \u2018edgewest\u2019",
])
def test_api_ambiguous_or_unsupported_selectors_never_query_sources(api, selectors):
    a, submit = api
    question = f"Investigate Slingshot LinkDown {selectors} at {AT}"
    assert service.literal_constraints(question).problem_code == "ambiguous_selector"
    result = submit(question).json()["result"]
    assert result["status"] == "needs_clarification"
    assert a.search.mapping_requests == a.search.searches == a.metric.queries == []


def test_returned_records_are_rechecked_against_switch_constraint(api):
    a, submit = api
    from tests.event_correlation_fixtures import EVENT
    a.search.raw_override = {"_shards": {"total": 1, "successful": 1, "failed": 0},
                             "hits": {"total": 1, "hits": [{"_source": EVENT, "_id": "e1"}]}}
    out = submit(f"Investigate Slingshot LinkDown on switch x1000c1r3b9 at {AT}").json()["result"]
    assert out["status"] == "no_event"
    assert out["event_correlation"]["event_exclusions"] == [{"reason": "switch_mismatch", "source_id": "e1"}]


@pytest.mark.parametrize("changes,want", [
    ({"event_correlation_cluster": "other-cluster"}, ["mismatched", "mismatched"]),
    ({"event_correlation_prometheus_cluster": "other-cluster"}, ["established", "mismatched"]),
    ({"event_correlation_opensearch_cluster": "other-cluster"}, ["mismatched", "established"]),
    ({"event_correlation_prometheus_cluster": " "}, ["established", "missing"]),
    ({"event_correlation_opensearch_cluster": ""}, ["missing", "established"]),
])
def test_api_requires_each_independently_asserted_scope(api, changes, want):
    a, submit = api
    positive = submit(Q).json()["result"]
    assert positive["status"] == "completed"
    assert len(a.search.searches) == 2 and len(a.metric.queries) == 1
    assert all("cluster" not in json.dumps(q["query"]) for q in positive["event_correlation"]["generated_queries"])

    # Keep the same endpoints and the same source adapters, and change only the indicated metadata.
    for calls in (a.search.mapping_requests, a.search.searches, a.metric.queries):
        calls.clear()
    a.settings = a.settings.model_copy(update=changes)
    result = submit(Q).json()["result"]
    assert result["status"] == "not_configured" and result["event_correlation"] is None
    sources = result["dataset_scope"]["sources"]
    assert [sources[key]["status"] for key in ("opensearch", "prometheus")] == want
    assert all(not source["backend_observed"] for source in sources.values())
    assert a.search.mapping_requests == a.search.searches == a.metric.queries == []


@pytest.mark.parametrize("question", [
    "List Slingshot LinkDown logs.",
    "Show recent Slingshot LinkDown logs for the impacted port.",
    "What does Slingshot LinkDown mean?",
    f"Slingshot LinkDown port state at {AT}",
    "Is Slingshot healthy this morning?",
    "Use Slingshot LinkDown as an example string when explaining OpenSearch queries.",
])
def test_ordinary_log_help_and_generic_questions_stay_on_existing_pipeline(agent, question):
    agent.ask(question)
    assert agent.pipeline_questions == [question]
    assert agent.search.mapping_requests == agent.search.searches == agent.metric.queries == []


def test_disabled_application_ignores_removed_sampling_variables(monkeypatch):
    from app.config import Settings

    monkeypatch.setenv("EVENT_CORRELATION_ENABLED", "false")
    monkeypatch.setenv("EVENT_CORRELATION_METRIC_STEP_SECONDS", "0")
    monkeypatch.setenv("EVENT_CORRELATION_SCRAPE_INTERVAL_SECONDS", "not-an-integer")
    settings = Settings(_env_file=None)
    disabled = Agent(monkeypatch, settings)
    disabled.ask(Q)
    assert not settings.event_correlation_enabled and disabled.pipeline_questions == [Q]


def test_enabled_invalid_source_endpoint_fails_before_discovery(monkeypatch, on):
    a = Agent(monkeypatch, on.model_copy(update={"prometheus_url": "https://[bad"}))
    answer = a.ask(Q)[0]["result"]
    assert answer["status"] == "not_configured" and answer["reason"] == "invalid_source_endpoint"
    assert "Prometheus" in answer["text"] and "https://[bad" not in answer["text"]
    assert a.search.mapping_requests == a.metric.queries == []


@pytest.mark.parametrize("shards", [
    [1], {}, None, {"total": True, "successful": 1, "failed": 0},
    {"total": 1, "successful": "1", "failed": 0},
    {"total": 1, "successful": 1, "failed": -1},
    {"total": 1, "successful": 1, "failed": 0, "skipped": True},
    {"total": 1, "successful": 0, "failed": 1, "failures": {"reason": "wrong"}},
])
def test_malformed_shard_response_cannot_be_api_no_event(api, shards):
    a, submit = api
    a.search.raw_override = {"_shards": shards, "hits": {"total": 0, "hits": []}}
    result = submit(Q).json()["result"]
    assert result["status"] == "stage_failed"
    assert result["event_correlation"]["failure"]["code"] == "endpoint_error"
    assert "_shards" in result["event_correlation"]["failure"]["message"]
    assert a.metric.queries == []


def test_late_source_cannot_start_later_stages_or_mutate_the_504_audit(api):
    import threading
    import time

    a, submit = api
    a.settings = a.settings.model_copy(update={"pipeline_timeout_seconds": 0.25})
    original = a.search.search
    entered, release, finished = (threading.Event() for _ in range(3))

    def delayed(*args):
        entered.set()
        release.wait(3)
        try:
            return original(*args)
        finally:
            finished.set()

    a.search.search = delayed
    start = time.monotonic()
    try:
        response = submit(Q)
        assert response.status_code == 504 and time.monotonic() - start < 1.5
        assert entered.is_set() and not finished.is_set()
        result = response.json()["result"]
        assert result["status"] == "stage_failed" and result["reason"] == "timeout"
        assert result["event_correlation"]["failure"]["stage"] == "event_query"
        assert result["event_correlation"]["findings_presented"] is False
        first, last = result["execution"]["requests"]
        assert (first["kind"], first["status"]) == ("mapping_discovery", "success")
        assert (last["kind"], last["status"]) == ("data_query", "timeout")
        assert last["may_still_be_running"]
        assert "may still be running" in result["text"]
        assert all(stage["outcome"] == "not_run" for stage in result["execution"]["stages"][1:])
    finally:
        release.set()
    assert finished.wait(2)
    assert a.search.mapping_requests == ["slingshot_portstate"] and a.metric.queries == []
    assert response.json()["result"] == result


def test_prometheus_retry_trace_records_every_actual_attempt_and_hides_secrets(monkeypatch, on):
    from app import prometheus_client
    from app.event_correlation.event_query import SLINGSHOT_PORTSTATE
    from app.event_correlation.execution import ExecutionTrace
    from app.event_correlation.search import source_diagnostic
    from app.opensearch_catalog.redaction import RedactionPolicy

    settings = on.model_copy(update={"prometheus_url": "https://name:pw@example.com/pathsecret?api_key=secret"})
    search = adapter([event(), job()])
    attempts = []

    def query(url, promql, instant, *, timeout):
        attempts.append((url, promql, instant, timeout))
        if len(attempts) == 1:
            return prometheus_client.ExecutionOutcome("endpoint_unreachable", error="connection refused")
        return metric_adapter([METRIC_SAMPLE]).query_instant(promql, instant)

    monkeypatch.setattr(prometheus_client, "query_instant", query)
    trace = ExecutionTrace(3)
    generator = QueryGenerator(lambda stage, facts, _problem: fixture_source_query(
        stage, json.loads(json.dumps(facts))))
    result = service.run(service.literal_constraints(Q), settings, generator=generator, search_port=search, trace=trace)
    assert result["status"] == "completed"
    calls = result["execution"]["requests"]
    assert [(c["kind"], c["parameters"]["index"]) for c in calls if c["kind"] == "mapping_discovery"] == [
        ("mapping_discovery", SLINGSHOT_PORTSTATE), ("mapping_discovery", "slurm_jobs-*")]
    prom = [c for c in calls if c["stage"] == "metric_query"]
    assert [(c["attempt"], c["retry"], c["status"]) for c in prom] == [
        (1, False, "endpoint_unreachable"), (2, True, "success")]
    assert all(c["parameters"] == {"query": attempt[1], "time": attempt[2].timestamp()}
               and 0 < attempt[3] <= 3 for c, attempt in zip(prom, attempts, strict=True))
    assert not any(value in json.dumps(result) for value in ("name:pw", "pathsecret", "api_key=secret"))
    diagnostic = source_diagnostic("https://user:pw@example.com/pathsecret?q=x Authorization: Bearer private",
                                   RedactionPolicy())
    assert "private" not in diagnostic and "pw" not in diagnostic and "pathsecret" not in diagnostic
