"""Unit and integration tests for Golden Signals telemetry (`app/telemetry.py`)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from app import telemetry
from app.api.routes_chat import ChatResponse

ALL_TWELVE_METRICS: tuple[str, ...] = (
    "adk_request_duration_seconds",
    "adk_pipeline_step_duration_seconds",
    "adk_requests_total",
    "adk_llm_tokens_total",
    "adk_query_validation_total",
    "adk_query_empty_results_total",
    "adk_llm_api_errors_total",
    "adk_alert_proposals_total",
    "adk_in_flight_requests",
    "adk_active_sessions_gauge",
    "process_resident_memory_bytes",
    "adk_build_info",
)


def _counter_value(metric, **labels) -> float:
    if labels:
        return float(metric.labels(**labels)._value.get())
    return float(metric._value.get())


def _histogram_count(metric, **labels) -> float:
    target = metric.labels(**labels) if labels else metric
    # In prometheus_client, _buckets stores non-cumulative per-bucket counts.
    return float(sum(bucket.get() for bucket in target._buckets))


def test_all_twelve_metrics_exported_in_exposition():
    payload = telemetry.generate_metrics_bytes().decode("utf-8")
    for metric_name in ALL_TWELVE_METRICS:
        assert metric_name in payload, f"Expected metric {metric_name!r} in /metrics output"


def test_context_managers_and_counter_helpers():
    in_flight_before = _counter_value(telemetry.adk_in_flight_requests)
    with telemetry.track_in_flight():
        assert _counter_value(telemetry.adk_in_flight_requests) == in_flight_before + 1
    assert _counter_value(telemetry.adk_in_flight_requests) == in_flight_before

    step_before = _histogram_count(
        telemetry.adk_pipeline_step_duration_seconds, step="catalog_search"
    )
    with telemetry.time_pipeline_step("catalog_search"):
        pass
    assert (
        _histogram_count(telemetry.adk_pipeline_step_duration_seconds, step="catalog_search")
        == step_before + 1
    )

    dur_before = _histogram_count(telemetry.adk_request_duration_seconds)
    telemetry.record_request_duration(0.42)
    assert _histogram_count(telemetry.adk_request_duration_seconds) == dur_before + 1

    req_before = _counter_value(telemetry.adk_requests_total, status="success")
    telemetry.record_request_status("success")
    assert _counter_value(telemetry.adk_requests_total, status="success") == req_before + 1

    prompt_before = _counter_value(telemetry.adk_llm_tokens_total, type="prompt")
    completion_before = _counter_value(telemetry.adk_llm_tokens_total, type="completion")
    total_before = _counter_value(telemetry.adk_llm_tokens_total, type="total")

    telemetry.record_usage_metadata(
        {"prompt_token_count": 120, "candidates_token_count": 45, "total_token_count": 165}
    )
    assert _counter_value(telemetry.adk_llm_tokens_total, type="prompt") == prompt_before + 120
    assert (
        _counter_value(telemetry.adk_llm_tokens_total, type="completion")
        == completion_before + 45
    )
    assert _counter_value(telemetry.adk_llm_tokens_total, type="total") == total_before

    # Total-only fallback when prompt/completion counts are absent
    telemetry.record_usage_metadata(SimpleNamespace(total_token_count=99))
    assert _counter_value(telemetry.adk_llm_tokens_total, type="total") == total_before + 99

    # Mock and boolean values are ignored safely
    telemetry.record_usage_metadata(MagicMock())
    telemetry.record_tokens(True, "total")
    assert _counter_value(telemetry.adk_llm_tokens_total, type="total") == total_before + 99

    valid_before = _counter_value(telemetry.adk_query_validation_total, result="valid")
    invalid_before = _counter_value(telemetry.adk_query_validation_total, result="invalid")
    telemetry.record_validation_result(True)
    telemetry.record_validation_result(False)
    assert _counter_value(telemetry.adk_query_validation_total, result="valid") == valid_before + 1
    assert (
        _counter_value(telemetry.adk_query_validation_total, result="invalid")
        == invalid_before + 1
    )

    empty_before = _counter_value(telemetry.adk_query_empty_results_total)
    telemetry.record_empty_result()
    assert _counter_value(telemetry.adk_query_empty_results_total) == empty_before + 1

    err_before = _counter_value(telemetry.adk_llm_api_errors_total, status_code="429")
    telemetry.record_llm_api_error(429)
    telemetry.record_llm_api_error(True)  # bool ignored
    assert _counter_value(telemetry.adk_llm_api_errors_total, status_code="429") == err_before + 1

    prop_before = _counter_value(telemetry.adk_alert_proposals_total, action="proposed")
    telemetry.record_alert_proposal("proposed")
    assert (
        _counter_value(telemetry.adk_alert_proposals_total, action="proposed") == prop_before + 1
    )

    telemetry.set_active_sessions_count(7)
    assert _counter_value(telemetry.adk_active_sessions_gauge) == 7
    telemetry.set_active_sessions_count(-5)
    assert _counter_value(telemetry.adk_active_sessions_gauge) == 0


def test_session_counting_and_request_id_helpers():
    assert telemetry.resolve_request_id("custom-id-123") == "custom-id-123"
    generated = telemetry.resolve_request_id(None)
    assert generated.startswith("req-") and len(generated) == 16

    with telemetry.request_id_scope("req-abc123"):
        assert telemetry._req_prefix() == "req=req-abc123 "
    assert telemetry._req_prefix() == ""

    nested = {"app": {"user1": {"s1": object(), "s2": object()}, "user2": {"s3": {}}}}
    assert telemetry.count_nested_sessions(nested) == 3
    assert telemetry.count_service_sessions(SimpleNamespace(sessions=nested)) == 3
    assert telemetry.count_service_sessions(SimpleNamespace(_sessions={"s1": {}})) == 1
    assert telemetry.count_service_sessions(None) == 0


def test_track_agent_turn_classifies_client_and_server_errors():
    client_before = _counter_value(telemetry.adk_requests_total, status="client_error")
    server_before = _counter_value(telemetry.adk_requests_total, status="server_error")

    with pytest.raises(HTTPException):
        with telemetry.track_agent_turn(session_counter=lambda: 2):
            raise HTTPException(status_code=403, detail="denied")

    with pytest.raises(RuntimeError):
        with telemetry.track_agent_turn(session_counter=lambda: 3):
            raise RuntimeError("boom")

    assert (
        _counter_value(telemetry.adk_requests_total, status="client_error") == client_before + 1
    )
    assert (
        _counter_value(telemetry.adk_requests_total, status="server_error") == server_before + 1
    )
    assert _counter_value(telemetry.adk_active_sessions_gauge) == 3


def test_metrics_endpoint_unauthenticated_on_main_app_with_api_key_and_oidc():
    """GET /metrics must stay open even when API_KEY and AUTHENTIK_ENABLED are both active."""
    from app.api.main import app as main_app
    from app.config import get_settings

    locked_settings = get_settings().model_copy(
        update={
            "api_key": "super-secret-key",
            "authentik_enabled": True,
            "oidc_issuer_url": "https://authentik.example.test/application/o/grafana-ai/",
            "oidc_client_id": "test-client",
            "oidc_client_secret": "test-secret",
            "oidc_redirect_uri": "http://localhost:8008/api/auth/callback",
            "session_secret_key": "a" * 32,
        }
    )

    with patch("app.api.main.get_settings", return_value=locked_settings), \
         patch("app.auth.dependencies.get_settings", return_value=locked_settings):
        with TestClient(main_app) as client:
            # No X-API-Key and no OIDC cookie: /metrics must still return 200 OK
            resp = client.get("/metrics")
            assert resp.status_code == 200
            assert "text/plain" in resp.headers["content-type"]
            assert resp.headers.get("X-Request-ID", "").startswith("req-")
            for metric_name in ALL_TWELVE_METRICS:
                assert metric_name in resp.text

            # Confirm protected routes remain locked when API_KEY is missing
            denied = client.get("/api/v1/capabilities")
            assert denied.status_code == 401


def test_metrics_endpoint_unauthenticated_on_run_server_with_api_key():
    from app.config import get_settings
    from run_server import app as legacy_app

    locked_settings = get_settings().model_copy(update={"api_key": "legacy-secret-key"})
    with patch("run_server.get_settings", return_value=locked_settings):
        with TestClient(legacy_app) as client:
            resp = client.get("/metrics")
            assert resp.status_code == 200
            assert resp.headers.get("X-Request-ID", "").startswith("req-")
            for metric_name in ALL_TWELVE_METRICS:
                assert metric_name in resp.text

            denied = client.get("/api/v1/capabilities")
            assert denied.status_code == 401


def test_health_and_metrics_do_not_pollute_query_request_totals():
    from app.api.main import app as main_app

    before_total = sum(
        _counter_value(telemetry.adk_requests_total, status=s)
        for s in ("success", "client_error", "server_error")
    )
    with TestClient(main_app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200
        assert client.get("/metrics").status_code == 200

    after_total = sum(
        _counter_value(telemetry.adk_requests_total, status=s)
        for s in ("success", "client_error", "server_error")
    )
    assert after_total == before_total


def test_main_app_query_chat_and_adk_chat_record_golden_signals(api_principal):
    from app.api.main import app as main_app

    fake_contract = {
        "mode": "single",
        "status": "ok",
        "reference_used": "references/node-exporter/cpu.md",
        "measurement_used": {
            "type": "raw_metric",
            "name": "node_load1",
            "source_metrics": [],
        },
        "data_source": "prometheus",
        "query": "node_load1",
        "time_range": {"from": "now-1h", "to": "now", "step": "60s"},
        "explanation": "test",
    }
    fake_executed = {
        **fake_contract,
        "execution": {"execution_status": "success", "result_type": "series", "series": []},
    }
    fake_chat_response = ChatResponse(
        status="ok",
        sessionId="sess-telemetry-test",
        intent="query",
        answer="All systems nominal.",
    )

    success_before = _counter_value(telemetry.adk_requests_total, status="success")
    duration_before = _histogram_count(telemetry.adk_request_duration_seconds)

    from app.config import get_settings

    deterministic_settings = get_settings().model_copy(
        update={"dependent_query_resolution_enabled": False}
    )

    with patch("app.api.routes_query.get_settings", return_value=deterministic_settings), \
         patch("app.api.routes_query.run_pipeline", new=AsyncMock(return_value=fake_contract)), \
         patch("app.api.routes_query.executor.execute_contract", return_value=fake_executed), \
         patch(
             "app.api.routes_chat._unified_chat_impl",
             new=AsyncMock(return_value=fake_chat_response),
         ), \
         patch(
             "app.api.routes_proposals.run_adk_agent",
             return_value={"status": "ok", "reply": "ADK reply", "conversationId": "c-1"},
         ):
        with TestClient(main_app) as client:
            r_query = client.post("/api/v1/query", json={"question": "node load"})
            assert r_query.status_code == 200

            r_chat = client.post("/api/chat", json={"message": "show cpu"})
            assert r_chat.status_code == 200

            r_adk = client.post("/api/adk/chat", json={"message": "summarize dashboards"})
            assert r_adk.status_code == 200

    assert _counter_value(telemetry.adk_requests_total, status="success") == success_before + 3
    assert _histogram_count(telemetry.adk_request_duration_seconds) == duration_before + 3
