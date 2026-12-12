# AI Agent Monitoring Guide (Google SRE 4 Golden Signals)

This guide documents the internal self-monitoring telemetry built into the Grafana AI Agent (`app/telemetry.py`), covering Google SRE's **4 Golden Signals** (Latency, Traffic, Errors, Saturation), Prometheus alerting rules, the provisioned Grafana dashboard, and the verification smoke test.

---

## 1. Exposed Endpoints & Request Tracing

Both FastAPI entrypoints expose unauthenticated Prometheus metrics and request-ID tracing:

| Entrypoint | Default Port | Metrics Endpoint | Tracing Header |
| :--- | :--- | :--- | :--- |
| `app.api.main:app` (primary API, React UI, Docker, RBAC/OIDC) | `:8008` (`./start.sh`) / `:8000` (`Dockerfile`) | `GET /metrics` | `X-Request-ID` |
| `run_server:app` (legacy ADK `ApiServer` gateway) | `:8008` | `GET /metrics` | `X-Request-ID` |
| Vite dev proxy (`ui/vite.config.ts`) | `:5173` | Proxies `/metrics` -> `:8008` | `X-Request-ID` |

- `/metrics` is explicitly exempt from `API_KEY` (`X-API-Key`) and Authentik OIDC (`require_principal`) guards so Prometheus can scrape without user credentials.
- Golden Signal request duration, status counters, and in-flight gauges are **route-scoped** to user AI query/chat endpoints (`POST /api/v1/query`, `POST /api/chat`, `POST /api/adk/chat`, `POST /api/conversations/{conversation_id}/messages`). Scrapes of `/metrics`, `/healthz`, `/readyz`, and auth/admin routes do not pollute query latency or QPS totals.
- Every request receives (or echoes) an `X-Request-ID` header (`req-<12-hex>`), bound to a `contextvars.ContextVar` so every `[telemetry]` log line is correlated to the originating request.

---

## 2. Exported Prometheus Metrics (12 Total)

All 12 metrics (11 Golden Signal metrics + `adk_build_info`) are defined in `app/telemetry.py` and pre-initialized with baseline labels at startup so `rate()` and `increase()` work immediately.

### Signal 1: Latency
| Metric | Type | Labels | Description & Instrumentation |
| :--- | :--- | :--- | :--- |
| `adk_request_duration_seconds` | Histogram | — | End-to-end query/chat turnaround time (SLA: p95 `< 4.0s`). Recorded by `track_agent_turn()`. |
| `adk_pipeline_step_duration_seconds` | Histogram | `step` | Per-stage latency: `catalog_search` (`app/catalog/runtime.py`), `llm_generation` (`app/llm_client.py` and `app/adk_agent.py`), `prometheus_fetch`, and `opensearch_fetch` (`app/executor.py`). |

### Signal 2: Traffic
| Metric | Type | Labels | Description & Instrumentation |
| :--- | :--- | :--- | :--- |
| `adk_requests_total` | Counter | `status` | Completed user queries/chats (`success`, `client_error`, `server_error`). |
| `adk_llm_tokens_total` | Counter | `type` | Tokens consumed across `app/llm_client.py` and `app/adk_agent.py` (`prompt`, `completion`, `total`). |

### Signal 3: Errors
| Metric | Type | Labels | Description & Instrumentation |
| :--- | :--- | :--- | :--- |
| `adk_query_validation_total` | Counter | `result` | Query contract validation outcomes (`valid`, `invalid`) in `app/pipeline.py` — tracks AI hallucinations. |
| `adk_query_empty_results_total` | Counter | — | Syntactically valid queries that executed with 0 returned series/hits (`app/executor.py`). |
| `adk_llm_api_errors_total` | Counter | `status_code` | Upstream LLM provider errors (`429`, `500`, `502`, `503`, `504`) from `app/llm_client.py` and `app/adk_agent.py`. |
| `adk_alert_proposals_total` | Counter | `action` | Alert rule lifecycle (`proposed`, `confirmed`, `discarded`, `failed`) across `app/agent.py`, `run_server.py`, `app/api/routes_chat.py`, `app/grafana_tools/alerting.py`, and `app/api/routes_proposals.py`. |

### Signal 4: Saturation
| Metric | Type | Labels | Description & Instrumentation |
| :--- | :--- | :--- | :--- |
| `adk_in_flight_requests` | Gauge | — | Concurrent user queries currently executing (`track_in_flight()`). |
| `adk_active_sessions_gauge` | Gauge | — | In-memory sessions across `SESSION_STORE`, `app.session_store`, `_CONVERSATIONS`, and ADK `session_service`. |
| `process_resident_memory_bytes` | Gauge | — | Python process RSS memory in bytes (Linux uses `prometheus_client`'s built-in `ProcessCollector`; Windows/non-procfs falls back to `psutil`). |

### Build Metadata
| Metric | Type | Labels | Description |
| :--- | :--- | :--- | :--- |
| `adk_build_info` | Gauge | `version`, `skill_name`, `python_runtime` | Static `1.0` gauge reporting skill version, name, and Python runtime. |

---

## 3. Prometheus Alerting Rules (17 Rules)

Defined in `prometheus/alert_rules.yml` under group `ai-agent-golden-signals` and mounted into Prometheus by `docker-compose.yml` (and `docker-compose.monitoring.yml`):

| Category | Alert Name | Condition | Severity |
| :--- | :--- | :--- | :--- |
| **Availability (1)** | `AIAgentServiceDown` | `max(up{job="ai-agent-backend"}) == 0` for `1m` | `critical` |
| **Latency (4)** | `AIAgentHighLatency` | p95 overall latency `> 4.0s` for `5m` | `warning` |
| | `AIAgentCriticalLatency` | p95 overall latency `> 8.0s` for `2m` | `critical` |
| | `AIAgentLLMGenerationSlow` | p95 `llm_generation` `> 3.0s` for `5m` | `warning` |
| | `AIAgentDatabaseFetchSlow` | p95 `prometheus_fetch\|opensearch_fetch` `> 1.5s` for `5m` | `warning` |
| **Traffic (3)** | `AIAgentTokenBurnSpike` | `> 1,000,000` tokens/hr for `15m` | `critical` |
| | `AIAgentTokenBudgetWarning` | `> 500,000` tokens/hr for `30m` | `warning` |
| | `AIAgentRequestSurge` | `> 20` QPS for `2m` | `warning` |
| **Errors (5)** | `AIAgentHighServerErrorRate` | `server_error` rate `> 5%` for `3m` | `critical` |
| | `AIAgentUpstreamQuotaExhausted` | HTTP `429` rate `> 0` for `1m` | `critical` |
| | `AIAgentUpstreamProviderOutage` | Upstream LLM `5xx` rate `> 0` for `2m` | `critical` |
| | `AIAgentHighHallucinationRate` | Validation failure rate `> 5%` for `5m` | `warning` |
| | `AIAgentHighEmptyResultRate` | Empty result rate `> 3%` for `5m` | `warning` |
| **Saturation (4)** | `AIAgentHighInMemorySessionCount` | `adk_active_sessions_gauge > 5000` for `10m` | `warning` |
| | `AIAgentCriticalSessionMemoryLeak` | `adk_active_sessions_gauge > 10000` for `5m` | `critical` |
| | `AIAgentConcurrencySaturation` | `adk_in_flight_requests > 50` for `2m` | `warning` |
| | `AIAgentProcessMemoryHigh` | Process RSS `> 1.5 GB` for `5m` | `warning` |

---

## 4. Provisioned Grafana Dashboard

- **File**: `grafana/dashboards/ai_agent_golden_signals.json`
- **Dashboard UID**: `ai-agent-golden-signals`
- **Folder**: `AI Observability Lab` (provisioned via `grafana/provisioning/dashboards/dashboards.yml` from `/var/lib/grafana/dashboards`)
- **Datasource**: Prometheus (`uid: PBFA97CFB590B2093`, provisioned via `grafana/provisioning/datasources/datasources.yml`)
- **Rows**:
  1. `Signal 1: Latency (Response Time & Step Decomposition)`
  2. `Signal 2: Traffic (Workload Demand & Token Spend)`
  3. `Signal 3: Errors (AI Hallucinations, Empty Results & Outages)`
  4. `Signal 4: Saturation (Memory Fullness & Concurrency Overload)`

---

## 5. Verification Smoke Test

Run the CLI smoke test against a running stack:

```bash
python3 scripts/smoke_test_monitoring.py
```

Useful options:

```bash
# Custom URLs or API key
python3 scripts/smoke_test_monitoring.py \
  --agent-url http://localhost:8008 \
  --prometheus-url http://localhost:9090 \
  --grafana-url http://localhost:3000 \
  --api-key "$API_KEY"

# Agent-only check without Prometheus/Grafana
python3 scripts/smoke_test_monitoring.py --skip-prometheus --skip-grafana --skip-query
```

When Authentik OIDC or `API_KEY` protection is enabled, `POST /api/v1/query` returning `401` or `403` is reported as a non-fatal `WARN` while `/metrics` is strictly verified to return `200 OK` without authentication.
