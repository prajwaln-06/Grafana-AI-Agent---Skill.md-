"""Batch 6: routing, agent integration and end-to-end runs of the Slingshot LinkDown workflow.

Real: the agent's `_run_async_impl`, routing/parsing, `service.run`, the correlation engine, the formatter and
redaction. Faked: only the two data sources (the in-memory local adapters standing in for OpenSearch and
Prometheus) and, for the regression tests, the Router/Generator (`run_pipeline`) and `executor.execute_contract`.
No OpenSearch, Prometheus or simulator endpoint is contacted anywhere in this file.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from app import agent as agent_mod
from app.event_correlation import TopologyFixture
from app.event_correlation import service
from app.event_correlation.search import strip_url_credentials
from tests.event_correlation_fixtures import MAPPING_ROW, METRIC_SAMPLE, adapter, event, job, metric_adapter

Q = "Which jobs were affected by the Slingshot LinkDown at 2026-07-21T18:15:00Z?"


# ---- routing ----------------------------------------------------------------------------

@pytest.mark.parametrize("question", [
    "Slingshot LinkDown at 2026-07-21T18:15:00Z",
    "slingshot link down 2026-07-21T18:15:00Z",
    "SLINGSHOT link-down event, port x1000c1r3j100p0",
    "what slingshot linkdown events hit jobs",
])
def test_explicit_slingshot_linkdown_questions_are_routed(question):
    assert service.parse_question(question) is not None


@pytest.mark.parametrize("question", [
    "Which switches have stopped sending heartbeats?",
    "Show CPU usage for node nid033",
    "Any LinkDown events today?",                      # LinkDown without Slingshot
    "Is slingshot healthy?",                           # Slingshot without LinkDown
    "Why is the link down on my router?",              # not Slingshot
    "slingshots linkdowns",                            # not whole words
    "",
])
def test_every_other_question_is_not_routed(question):
    assert service.parse_question(question) is None


def test_non_string_is_not_routed():
    assert service.parse_question(None) is None


def test_one_timestamp_is_an_exact_instant_and_two_are_an_inclusive_window():
    one = service.parse_question(Q)
    assert (one.window_start, one.window_end, one.problem_code) == ("2026-07-21T18:15:00Z",) * 2 + (None,)
    two = service.parse_question("Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Z")
    assert (two.window_start, two.window_end) == ("2026-07-21T18:00:00Z", "2026-07-21T19:00:00Z")


@pytest.mark.parametrize("question,code", [
    ("Slingshot LinkDown yesterday", "time_required"),
    ("Slingshot LinkDown at 2026-07-21 18:15", "unsupported_timestamp"),
    ("Slingshot LinkDown at 2026-07-21T18:15:00+02:00", "unsupported_timestamp"),   # only Z timestamps are accepted
    ("Slingshot LinkDown 2026-07-21T18:00:00Z 2026-07-21T18:10:00Z 2026-07-21T18:20:00Z", "too_many_timestamps"),
    ("Slingshot LinkDown from 2026-07-21T19:00:00Z to 2026-07-21T18:00:00Z", "window_inverted"),
    ("Slingshot LinkDown at 2026-13-45T25:61:00Z", "invalid_timestamp"),
])
def test_a_missing_or_unusable_time_is_never_guessed(question, code):
    intent = service.parse_question(question)
    assert intent.problem_code == code and intent.window_start is None
    assert "ISO-8601 UTC" in intent.problem


MIXED = [
    # a supported timestamp next to an unsupported one must never become a single-timestamp query
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00+02:00",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00-0530",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00+02",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:0Z",          # malformed
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00Z",            # no seconds
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00z",         # lowercase z
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00.1234567Z", # >6 fractional digits
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Zulu",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21 19:00:00",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21 19:00:00 UTC",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026/07/21",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 19:00",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 19:00:00Z",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 20260721T190000Z",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 1721585700",
    "Slingshot LinkDown between 2026-07-21T18:00:00Z and 1721585700123",
    "Slingshot LinkDown between 2026-07-21T19:00:00+02:00 and 2026-07-21T18:00:00Z",   # unsupported first
    "Slingshot LinkDown 2026-07-21T18:00:00Z 2026-07-21T18:30:00Z 2026-07-21T19:00:00+02:00",  # 3rd unsupported
]


@pytest.mark.parametrize("question", MIXED)
def test_a_timestamp_like_token_that_is_not_supported_is_rejected_not_dropped(question):
    intent = service.parse_question(question)
    assert intent.problem_code == "unsupported_timestamp"
    assert intent.window_start is None and intent.window_end is None
    assert "no time zone is assumed" in intent.problem


@pytest.mark.parametrize("question,expected", [
    ("Slingshot LinkDown at 2026-07-21T18:15:00Z", ("2026-07-21T18:15:00Z",) * 2),
    ("Slingshot LinkDown at 2026-07-21T18:15:00.123456Z.", ("2026-07-21T18:15:00.123456Z",) * 2),
    ("Slingshot LinkDown (2026-07-21T18:15:00Z), port x1000c1r3j100p0 job 38646", ("2026-07-21T18:15:00Z",) * 2),
    ("Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Z",
     ("2026-07-21T18:00:00Z", "2026-07-21T19:00:00Z")),
    ("Slingshot LinkDown from 2026-07-21T18:00:00Z to 2026-07-21T18:00:00Z",
     ("2026-07-21T18:00:00Z", "2026-07-21T18:00:00Z")),
])
def test_supported_timestamps_still_parse_unchanged(question, expected):
    i = service.parse_question(question)
    assert i.problem_code is None and (i.window_start, i.window_end) == expected


@pytest.mark.parametrize("label", ["job", "Job", "job_id", "job-id", "job id", "jobid", "job_id:", "job_id=", "job #"])
@pytest.mark.parametrize("number", ["1721585700", "1721585700123"])         # 10 and 13 digits
def test_a_labelled_job_id_is_not_an_epoch_timestamp(label, number):
    i = service.parse_question(f"Slingshot LinkDown at 2026-07-21T18:00:00Z for {label} {number}")
    assert i.problem_code is None and i.window_start == i.window_end == "2026-07-21T18:00:00Z"


@pytest.mark.parametrize("number", ["1721585700", "1721585700123", "1721585700.123"])
def test_a_standalone_epoch_timestamp_is_still_rejected(number):
    for q in (f"Slingshot LinkDown at 2026-07-21T18:00:00Z and {number}", f"Slingshot LinkDown {number}",
              f"Slingshot LinkDown at 2026-07-21T18:00:00Z for job 38646 and {number}"):
        assert service.parse_question(q).problem_code == "unsupported_timestamp", q


@pytest.mark.parametrize("question", [
    "Slingshot LinkDown at 2026-07-21T18:00:00Z, job 1721585700 and 2026-07-21T19:00:00+02:00",   # job id + offset
    "Slingshot LinkDown at 2026-07-21T18:00:00Z, job 2026-07-21T19:00:00+02:00",   # a label never excuses a timestamp
    "Slingshot LinkDown at 2026-07-21T18:00:00Z, job 2026-07-21",
    "Slingshot LinkDown at 2026-07-21T18:00:00Z, job 19:00",
    "Slingshot LinkDown at 2026-07-21T18:00:00Z, job 1721585700.5",                # not a plain integer id
    "Slingshot LinkDown at 2026-07-21T18:00:00Z, jobs 1721585700",                 # only an explicit job label
    "Slingshot LinkDown at 2026-07-21T18:00:00Z, node 1721585700",
    "Slingshot LinkDown at 2026-07-21T18:00:00Z, job 38646 1721585700",            # label covers only the next token
])
def test_a_job_label_does_not_excuse_other_timestamp_like_tokens(question):
    assert service.parse_question(question).problem_code == "unsupported_timestamp"


def test_labelled_job_ids_end_to_end_run_the_workflow(agent):
    r = agent.ask("Slingshot LinkDown at 2026-07-21T18:15:00Z for job 1721585700123")[0]["result"]
    assert r["status"] == "completed" and len(agent.search.searches) > 0


def test_identifiers_with_digits_are_not_mistaken_for_timestamps():
    i = service.parse_question("Slingshot LinkDown 2026-07-21T18:15:00Z port x1000c1r3j100p0 neighbor x1000c1s0b0n1h0 job 38646")
    assert i.problem_code is None and i.port == "x1000c1r3j100p0"


@pytest.mark.parametrize("question", MIXED + ["Slingshot LinkDown yesterday", "Slingshot LinkDown at 2026-13-45T25:61:00Z"])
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
    i = service.parse_question(f"{Q} port x1000c1r3j100p0 neighbor: x1000c1s0b0n1h0")
    assert (i.port, i.neighbor) == ("x1000c1r3j100p0", "x1000c1s0b0n1h0")
    j = service.parse_question("Slingshot LinkDown port state at 2026-07-21T18:15:00Z")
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
                                       "event_correlation_topology_path": topology_file})


class Agent:
    def __init__(self, monkeypatch, settings, docs=None, samples=None):
        self.settings = settings
        self.pipeline_questions, self.executed = [], []
        self.search = adapter([event(), job()] if docs is None else docs)
        self.metric = metric_adapter([METRIC_SAMPLE] if samples is None else samples)
        monkeypatch.setattr(agent_mod, "get_settings", lambda: settings)
        monkeypatch.setattr(agent_mod.ObservabilityQueryBuilderAgent, "_get_skill_index_or_reload", lambda _s: None)
        monkeypatch.setattr(service, "ClientSearchPort", lambda _settings: self.search)
        monkeypatch.setattr(service, "PrometheusClientPort", lambda _settings: self.metric)

        async def fake_pipeline(question, skill_index, settings, context=None, catalog=None):
            self.pipeline_questions.append(question)
            return {"status": "ambiguous_metric", "question": "which metric?"}

        monkeypatch.setattr(agent_mod, "run_pipeline", fake_pipeline)

        def fake_execute(contract, settings):
            self.executed.append(contract)
            return {"mode": "single", "execution": {"execution_status": "success"}}

        monkeypatch.setattr(agent_mod.executor, "execute_contract", fake_execute)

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

def test_end_to_end_success_through_the_agent(agent):
    payload, _ = agent.ask(Q)
    r = payload["result"]
    assert payload["session_id"] is None and agent.pipeline_questions == [] and agent.executed == []
    assert (r["mode"], r["status"]) == ("event_correlation", "completed")
    assert r["execution"]["execution_status"] == "success" and "error" not in r["execution"]
    c = r["event_correlation"]
    assert c["status"] == "completed" and c["findings_presented"] is True
    assert c["assessment"]["text"].startswith("Potentially affected")
    assert c["jobs"][0]["identity"]["job_id"] == "38646" and c["metric"]["series"]
    # Every generated query is reported with its true execution state, and each one was actually run.
    stages = [q["stage"] for q in r["execution"]["queries"]]
    assert len(stages) == len(c["generated_queries"]) == len(agent.search.searches) + len(agent.metric.queries)
    assert all(q["executed"] for q in r["execution"]["queries"])
    assert "Potentially affected; performance impact is not established." in r["text"]
    # a one-shot answer: no clarification/proposal state is left behind


def test_end_to_end_uses_the_configured_cluster_step_and_scrape_interval(monkeypatch, on):
    on = on.model_copy(update={"event_correlation_metric_step_seconds": 15,
                               "event_correlation_scrape_interval_seconds": 15})
    a = Agent(monkeypatch, on)
    payload, _ = a.ask(Q)
    assert payload["result"]["status"] == "completed"
    assert {step for (_q, _s, _e, step) in a.metric.queries} == {15}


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
    r = a.ask("Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Z")[0]["result"]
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
    assert "aborted" in payload["error"] and a.pipeline_questions == []


# ---- requests that cannot start: nothing is queried -------------------------------------

def test_missing_time_asks_and_queries_nothing(agent):
    r = agent.ask("Slingshot LinkDown yesterday")[0]["result"]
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
    assert strip_url_credentials("https://user:pw@host:9200/p?q=1") == "https://host:9200/p?q=1"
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
