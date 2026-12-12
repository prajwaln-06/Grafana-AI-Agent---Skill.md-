# Architecture & Working Guide

This document describes how the Grafana AI Agent processes user requests, enforces RBAC/OIDC security, executes observability queries and Grafana mutations, and emits 360-degree telemetry.

---

## 1. High-Level System Architecture

```text
Browser (React UI :5173)
  │  Vite proxy (/api, /metrics, /readyz, /healthz)
  ▼
FastAPI Primary Server (app/api/main.py :8008 / :8000)
  ├── Middleware: CORSMiddleware -> api_key_guard -> _trace_request_id (X-Request-ID + ContextVar)
  ├── Public Routers: routes_health (/healthz, /readyz, /metrics), routes_auth (Authentik OIDC)
  └── Protected Routers (Depends(require_principal) + RBAC Policy):
        ├── routes_query     (POST /api/v1/query)
        ├── routes_chat      (POST /api/chat, POST /api/v1/alerts/confirm)
        ├── routes_proposals (POST /api/adk/chat, /api/conversations/{id}/messages, /api/alert-proposals/*)
        └── routes_admin     (RBAC user/role/folder/pending-deletion administration)
  │
  ├── Query Pipeline (app/pipeline.py)
  │     ├── Structured Metric Catalog (app/catalog/runtime.py)  [step: catalog_search]
  │     ├── Direct LLM Client (app/llm_client.py)               [step: llm_generation, tokens, API errors]
  │     ├── Contract Validator (app/validator.py)               [adk_query_validation_total]
  │     └── Query Executor (app/executor.py)                    [steps: prometheus_fetch / opensearch_fetch, empty_results]
  │
  ├── Google ADK Conversational Agent (app/adk_agent.py)        [step: llm_generation, tokens, API errors]
  │     └── Grafana Tool Suite (app/grafana_tools/*)            [alert proposals, dashboards, RBAC scope checks]
  │
  └── Persistence & External Services
        ├── PostgreSQL (:5432)  — Users, roles, scopes, proposals, audit log
        ├── Prometheus (:9090)  — Infrastructure metrics + AI Agent /metrics + 17 Golden Signal alerts
        ├── Grafana (:3000)     — Provisioned dashboards (UID PBFA97CFB590B2093)
        └── Authentik OIDC      — External identity provider (optional)
```

A secondary legacy ADK `ApiServer` gateway (`run_server.py:app`) is also maintained for ADK-native clients and carries the same `/metrics`, `X-Request-ID`, `API_KEY`, and `track_agent_turn()` instrumentation.

---

## 2. Request Lifecycle

1. **Ingress & Correlation**:
   - `_trace_request_id` reads an incoming `X-Request-ID` header or mints `req-<12-hex>`, stores it on `request.state.request_id`, binds it into `telemetry.request_id_scope()`, and echoes it on the HTTP response.
   - `api_key_guard` checks `X-API-Key` when `API_KEY` is configured (exempting `/healthz`, `/readyz`, `/metrics`, `/docs`, `/openapi.json`).
   - Protected routes resolve the authenticated `Principal` via `require_principal` (Authentik OIDC session or dev-mode fallback when `AUTHENTIK_ENABLED=false`).
2. **Route-Scoped Golden Signal Tracking**:
   - User-facing query/chat handlers enter `telemetry.track_agent_turn(session_counter=...)`.
   - Entry increments `adk_in_flight_requests`; exit records elapsed latency in `adk_request_duration_seconds`, increments `adk_requests_total{status=...}` (`success`, `client_error`, or `server_error`), updates `adk_active_sessions_gauge`, and emits a structured `[telemetry] req=<id> request_complete ...` log line.
3. **Catalog Retrieval & LLM Generation**:
   - `app/catalog/runtime.py` narrows candidate metrics from the structured catalog inside `time_pipeline_step("catalog_search")`.
   - `app/llm_client.py` (deterministic query pipeline) and `app/adk_agent.py` (ADK multi-tool chat/dashboard turns) both wrap LLM calls in `time_pipeline_step("llm_generation")`, extract token counts via `record_usage_metadata()`, and record upstream provider failures (`429`, `5xx`) via `record_llm_api_error()`.
4. **Validation & Execution**:
   - `app/pipeline.py` validates synthesized query contracts with `app/validator.py` (preserving Principle 9 confirmed-label semantics) and records `valid`/`invalid` in `adk_query_validation_total`.
   - `app/executor.py` runs PromQL (`prometheus_fetch`) or OpenSearch (`opensearch_fetch`) queries and increments `adk_query_empty_results_total` whenever a valid query returns zero data points.
5. **Alert Proposal Lifecycle**:
   - Proposals generated via `app/agent.py`, `app/api/routes_chat.py`, or `app/grafana_tools/alerting.py` record `adk_alert_proposals_total{action="proposed"}`.
   - Human confirmation/approval/rejection flows in `run_server.py`, `app/api/routes_chat.py`, and `app/api/routes_proposals.py` record `confirmed`, `discarded`, or `failed`.

---

## 3. 360-Degree Observability

The repository combines two complementary monitoring layers in a single Prometheus + Grafana stack:

1. **External Infrastructure Monitoring**:
   - Simulated fleet (`node-00`–`node-03:9200`), `node-exporter:9100`, `cadvisor:8080`, `demo-metrics:8000`, and optional NVIDIA `dcgm-exporter:9400`.
2. **Internal AI Agent Self-Monitoring**:
   - `ai-agent-backend` scrape job (`prometheus/prometheus.yml`) collecting all 12 metrics from `/metrics` on `:8008` / `:8000`.
   - 17 SRE alerting rules (`prometheus/alert_rules.yml`) covering Availability, Latency, Traffic, Errors, and Saturation.
   - Pre-provisioned Grafana dashboard (`grafana/dashboards/ai_agent_golden_signals.json`) using canonical datasource UID `PBFA97CFB590B2093`.
