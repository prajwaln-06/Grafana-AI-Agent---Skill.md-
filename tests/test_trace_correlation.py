from types import SimpleNamespace

from scripts import trace_correlation


def test_missing_time_grade_requires_a_clarification():
    args = SimpleNamespace(time="2026-12-13T13:00:34Z", port="test-port", node="test-node")
    result, _ = trace_correlation.grade("EX-02", [({"status": "unmapped"}, None)], args)
    assert not all(check["ok"] for check in result)
    clarification = {"status": "declined", "reason": "parameter_requires_clarification",
                     "clarification": "Please give the exact UTC time."}
    result, _ = trace_correlation.grade("EX-02", [(clarification, None)], args)
    assert all(check["ok"] for check in result)


def test_trace_does_not_replay_a_query_the_agent_skipped(monkeypatch):
    def unexpected_replay(*args, **kwargs):
        raise AssertionError("A skipped lookup must not send a backend query")

    monkeypatch.setattr(trace_correlation, "replay_opensearch", unexpected_replay)
    monkeypatch.setattr(trace_correlation, "replay_prometheus", unexpected_replay)
    lookups = [{"data_source": "opensearch", "query": {"query": {}}, "execution_status": "not_executed"},
               {"data_source": "prometheus", "query": "example_metric", "execution_status": "not_executed"}]
    intents, _ = trace_correlation.build_intents({"mode": "multi", "results": lookups}, SimpleNamespace(), {})
    assert all(intent["phases"]["5_direct_replay"]["skipped"] for intent in intents)


def test_a_single_replay_does_not_compare_as_a_complete_analysis(monkeypatch):
    monkeypatch.setattr(trace_correlation, "replay_opensearch", lambda *args: {"skipped": False})
    lookup = {"data_source": "opensearch", "query": {"query": {}}, "execution_status": "success",
              "analysis": {"type": "absence"}}
    intents, _ = trace_correlation.build_intents(lookup, SimpleNamespace(os_url="http://localhost", timeout=1), {})
    comparison = intents[0]["phases"]["6_comparison"]
    assert comparison["match"] is None and "first query" in comparison["reason"]
