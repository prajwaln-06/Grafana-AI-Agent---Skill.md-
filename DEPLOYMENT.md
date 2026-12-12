# Deployment & Operations Runbook

This runbook covers local development, Docker Compose deployment, RBAC/Authentik integration, and monitoring verification for the Grafana AI Agent.

---

## 1. Prerequisites

- Python 3.11+ with virtual environment (`.venv`) and dependencies installed:
  ```bash
  pip install -r requirements.txt
  ```
- Node.js 18+ (for the React UI in `ui/`)
- Docker & Docker Compose v2
- `.env` configured from `.env.example` (LLM provider credentials, `PROMETHEUS_URL`, `GRAFANA_URL`, `DATABASE_URL`, and optional Authentik OIDC variables)

---

## 2. Port & Service Topology

| Service | Default URL | Notes |
| :--- | :--- | :--- |
| React UI (Vite dev server) | `http://localhost:5173` | Proxies `/api`, `/metrics`, `/readyz`, `/healthz` to backend `:8008` |
| AI Agent Backend (`app.api.main:app`) | `http://localhost:8008` (`./start.sh`) or `:8000` (`Dockerfile`) | Primary FastAPI server (RBAC, OIDC, chat/query/proposals, `/metrics`) |
| Prometheus | `http://localhost:9090` | Scrapes cluster fleet, `node-exporter`, `cadvisor`, `demo-metrics`, and `ai-agent-backend` (`:8008` & `:8000`) |
| Grafana OSS | `http://localhost:3000` | Default credentials `admin` / `admin`; datasource UID `PBFA97CFB590B2093` |
| PostgreSQL (RBAC store) | `localhost:5432` | User/role/scope/proposal/audit persistence (`grafana_ai`) |
| Authentik OIDC (optional) | Separate Compose project | See `AUTHENTIK_SETUP_GUIDE.md` |

---

## 3. Recommended Full-Stack Startup (`docker-compose.yml`)

The canonical `docker-compose.yml` starts the full observability & RBAC infrastructure stack (simulated fleet `node-00`–`node-03`, `prometheus` with `alert_rules.yml`, `node-exporter`, `cadvisor`, `demo-metrics`, `grafana`, and `postgres`):

```bash
# 1. Start infrastructure (Prometheus, Grafana, Postgres, simulated fleet)
docker compose up -d --build

# 2. Start the AI Agent backend (:8008) + React UI (:5173) on the host
./start.sh
```

### Containerized Agent Alternative

To run the backend container instead of `./start.sh`, enable the `agent` profile (uses `network_mode: host` so `.env` `localhost` URLs continue to work unchanged):

```bash
docker compose --profile agent up -d --build
```

---

## 4. Lightweight Local Monitoring Alternative (`docker-compose.monitoring.yml`)

If you only want Prometheus, Grafana, and `node-exporter` (without the simulated fleet or PostgreSQL), use the standalone monitoring file:

```bash
docker compose -f docker-compose.monitoring.yml up -d
```

> **Important**: Do **not** run `docker-compose.yml` and `docker-compose.monitoring.yml` simultaneously — both bind host ports `9090` (Prometheus) and `3000` (Grafana).

---

## 5. Authentication & RBAC Configuration

- **Development mode** (`AUTHENTIK_ENABLED=false`, default): Protected routes operate without OIDC login (a startup warning is logged).
- **Production / OIDC mode** (`AUTHENTIK_ENABLED=true`): Authentication is **fail-closed** — incomplete OIDC configuration aborts startup. Follow `AUTHENTIK_SETUP_GUIDE.md` to run Authentik in its own Compose project.
- **API Key guard** (`API_KEY=<secret>`): When set, all non-public routes require `X-API-Key`.
- **Always-public infrastructure paths**: `/healthz`, `/readyz`, `/metrics`, `/docs`, `/openapi.json` remain unauthenticated so liveness probes and Prometheus scrapes continue working when `API_KEY` or `AUTHENTIK_ENABLED=true` is active.

---

## 6. Post-Deployment Verification

1. **Check backend readiness & metrics**:
   ```bash
   curl -s http://localhost:8008/readyz
   curl -sI http://localhost:8008/metrics | grep -iE 'HTTP/|x-request-id'
   ```
2. **Run the monitoring smoke test**:
   ```bash
   python3 scripts/smoke_test_monitoring.py
   ```
3. **Inspect Grafana**:
   - Open `http://localhost:3000` -> Dashboards -> **AI Observability Lab** -> **AI Agent — 4 Golden Signals Monitoring**.
4. **Inspect Prometheus targets & alert rules**:
   - Targets: `http://localhost:9090/targets` (`ai-agent-backend` should show at least one `UP` target).
   - Rules: `http://localhost:9090/rules` (`ai-agent-golden-signals` group with 17 rules).
5. **Run the automated test suite**:
   ```bash
   .venv/bin/pytest
   ```
