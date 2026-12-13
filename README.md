# observability-query-builder backend

Standalone FastAPI service that takes a natural-language question, runs it
through the `observability-query-builder` skill package (Router → Generator
→ deterministic Validator → Executor), executes the resulting query against
Prometheus and/or OpenSearch, and returns frontend-ready, chart-shaped JSON.

**If you're on the frontend team, or just want the full picture (input/output
contract, what's implemented vs. pending, how to test, how to update this
folder later): read [`docs/archive/HANDOFF.md`](docs/archive/HANDOFF.md) first.** This README is the
short, developer-facing "how do I run this" version.

## Local simulator and agent

From the simulator's compose directory, start the stack with `docker compose -f docker-compose.yml -f docker-compose.opensearch.yml up -d`. The local stack uses Prometheus on 9090, OpenSearch on 9250, and the simulator controller on 8000. In a repository PowerShell terminal, set `$env:AGENT_PORT="8100"` and run `.\.venv\Scripts\python.exe run_server.py`. Load `. .\scripts\qa_helpers.ps1` in the query terminal.

## Repository housekeeping

Write generated output under `testlogs/` or the system temporary directory. Edit the existing file instead of creating fixed, versioned or timestamped copies. Keep scratch scripts in the temporary directory and out of commits. Update existing Markdown documentation. Finish each task by checking `git status --porcelain` for intended changes only.

## Before trying real questions: verify the two things that couldn't be tested from a sandbox

Neither the Gemini API call nor a live Prometheus/OpenSearch connection could
be exercised while building or reviewing this (no network path to either from
that environment). Run these two scripts, in order, before trying real
questions — they isolate exactly which layer is broken if something doesn't
work, instead of debugging a full pipeline run blind:

```bash
python3 scripts/smoke_test_gemini.py       # is the SDK call itself working?
python3 scripts/smoke_test_prometheus.py   # is Prometheus reachable the way the code expects?
```

If you're also turning on `ALERT_RULE_CREATION_ENABLED` (SKILL.md §12), run
one more, first:

```bash
python3 scripts/smoke_test_grafana.py      # is Grafana reachable, and do the folder/datasource UIDs actually exist?
```

Once these pass, work through `skills/evals/regression-cases.md` — the skill
package's own hand-authored test questions, covering routing, ambiguity,
comparisons, panic mode, and label-fabrication prevention. That's the
concrete, ready-made test plan; no need to invent test questions from
scratch. `docs/archive/HANDOFF.md` has a fuller step-by-step testing checklist.

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt   # includes prod requirements + pytest/httpx

cp .env.example .env                  # fill in a real GEMINI_API_KEY
# Confirm PROMETHEUS_URL / OPENSEARCH_URL match your local setup
# (defaults: http://localhost:9090, http://localhost:9200)

python run_server.py
```

The sample configuration enables `DEPENDENT_QUERY_RESOLUTION_ENABLED=true` so
compound questions can combine OpenSearch and Prometheus evidence. The Router
selects each lookup, and the Generator receives the earlier results a lookup
depends on. Use the registered links to extend the supported relationships.
Set `DEPENDENT_QUERY_RESOLUTION_ENABLED=true` in an existing local `.env` to
enable the same behavior.

Then:

**PowerShell (Windows):**
```powershell
# Using Invoke-RestMethod (recommended for PowerShell)
Invoke-RestMethod -Uri http://localhost:8100/api/v1/query -Method Post -ContentType "application/json" -Body '{"question": "compare CPU utilization on node-1 and node-2 over the last hour"}'

# Or using curl.exe (call curl.exe explicitly in PowerShell to bypass the Invoke-WebRequest alias)
curl.exe -s -X POST http://localhost:8100/api/v1/query -H "Content-Type: application/json" -d "{\"question\": \"compare CPU utilization on node-1 and node-2 over the last hour\"}"
```

**Bash / macOS / Linux:**
```bash
curl -X POST http://localhost:8100/api/v1/query \
  -H 'Content-Type: application/json' \
  -d '{"question": "compare CPU utilization on node-1 and node-2 over the last hour"}'
```

## Running tests

```bash
python -m pytest tests -q
```

Always pass the path `tests`. All tests are deterministic (every backend and LLM call is mocked) — no live
Prometheus/OpenSearch/Gemini connection required to run the suite. Run
`pytest -q` and check the final count yourself; don't trust a number typed
here, since it drifts every time a test is added.

## Project layout

```
run_server.py          FastAPI wrapper instantiating the ADK ApiServer and
                         overlaying compatibility routes.
app/
  agent.py              Defines the custom ADK Agent ObservabilityQueryBuilderAgent.
  skill_index.py        Parses SKILL.md's routing table + sections. The
                         single source of truth for "what does this skill
                         cover and where does each piece live" -- nothing
                         about specific exporters/metrics is hardcoded here.
                         This is what makes a new domain file "automatically
                         known" after adding a routing row + restart/reload.
  time_utils.py          Relative time expression resolution (now, now-1h,
                          now/d, ...), shared by both backends.
  prometheus_client.py   Prometheus HTTP client: instant + range queries,
                          automatic step-widening on "too many samples".
  opensearch_client.py   OpenSearch HTTP client: search/aggregation
                          execution, plus live index/mapping discovery.
  label_discovery.py     Live Prometheus label-key discovery (Principle 9).
  field_discovery.py     Legacy OpenSearch Attributes.* key discovery (superseded
                          by opensearch_catalog/field_catalog.py; kept for its tests).
  opensearch_catalog/     The OpenSearch part: index registry (the only place
                          index and field names live), live field catalog,
                          guard (reject-and-explain query checker), severity,
                          redaction, result metadata, and the five multi-step
                          analyses (analysis.py). See currentstatus.md.
  normalizer.py          Converts raw backend responses into the three
                          frontend-facing shapes: series / buckets / hits.
                          Also where NaN/Infinity sanitization happens.
  validator.py            Deterministic (no-LLM) contract validation --
                          structural conformance, fabricated-metric and
                          fabricated-label detection, time-grammar checks.
  executor.py             Deterministic dispatch: runs a validated contract
                          entry against the right backend, per-entry
                          failure isolation.
  llm_client.py           The only module that calls the Gemini API.
  grafana_client.py       Thin wrapper around Grafana's Alerting
                          Provisioning HTTP API. The ONLY module that ever
                          writes to Grafana, and only ever called from
                          run_server.py's confirmation endpoint --
                          never from pipeline.py/executor.py. See SKILL.md
                          §12 and docs/archive/HANDOFF.md's "Alert Rule Creation" section.
  pipeline.py             Router -> Generator -> Validator orchestration,
                          plus partial-datasource-coverage handling (see
                          pipeline.py's module docstring).
  catalog/                 Metric catalog. runtime.py publishes the effective
                          catalog (catalog.json + reviews.json + optional
                          live Prometheus reconciliation) that the pipeline
                          reads; reviews.py stores human approve/reject
                          decisions. See "Reviewing newly discovered metrics".
  config.py                Typed settings (env vars, see .env.example).
skills/                    The observability-query-builder skill package
                            (SKILL.md + references/). Replace this directory
                            wholesale to update the skill; nothing in app/
                            needs to change for routing-table-level updates.
tests/                     Unit + integration tests for every module above,
                            run with `python -m pytest tests -q`.
docs/                      SKILL_AUTHOR_CONTRACT.md, SMOKE_TEST.md, NEXT_PHASE.md.
docs/archive/currentstatus.md           Plain-language tour of the OpenSearch part.
docs/archive/progress.md                Every decision of the OpenSearch merge, and open flags.
```

## API

### `POST /api/v1/query`

```json
{"question": "compare CPU utilization on node-1 and node-2 over the last hour"}
```

Returns `{"result": {...}, "session_id": null}`. `result` is SKILL.md §9's
Output Contract with an `execution` block attached to every `ok`/
`panic_mode_best_effort` entry. If the result needs a clarifying answer
(`ambiguous_metric`, or `declined` with reason
`parameter_requires_clarification`), `session_id` is non-null and the query
is NOT executed yet — send it back as:

```json
{"question": "the available one, not free", "session_id": "<the returned id>"}
```

See `docs/archive/HANDOFF.md` for the full, worked-example breakdown of every shape
`result` can take.

### `POST /api/v1/alerts/confirm`

SKILL.md §12's confirmation step -- the only endpoint that ever creates
anything in Grafana. Only reachable when `ALERT_RULE_CREATION_ENABLED=true`
(see `.env.example`); disabled by default. Takes ONLY a `session_id` from a
prior `alert_rule_proposed` result, never a restated rule payload:

```json
{"session_id": "<the id returned alongside an alert_rule_proposed result>"}
```

```json
{"session_id": "<...>", "confirm": false}
```

`confirm` defaults to `true`. Setting it to `false` discards the proposal
without creating anything -- the session is consumed either way (single-use).
Returns `{"status": "created", "rule_uid": "...", "deeplink": "..."}` on
success, or a 4xx/5xx with an explanatory `detail` otherwise (expired/
unknown session → 410; session isn't a pending alert proposal → 409; feature
disabled → 403; Grafana misconfigured → 500; Grafana unreachable/erroring →
502; a rule with the same title/folder already exists → 409). See
`docs/archive/HANDOFF.md`'s "Alert Rule Creation" section for the full flow and required
Grafana-side setup.

### `GET /healthz` / `GET /readyz`

Liveness / readiness. `/readyz` confirms the skill package loaded.

### `GET /api/v1/capabilities`

Introspection: the currently-loaded skill's routing table, so a frontend
can know what's covered without learning it from a failed query.

### `POST /api/v1/admin/reload-skill`

Re-parses SKILL.md's routing table without a process restart — needed after
adding a brand-new routing row (a new exporter, a new previously-unrouted
domain file). Editing the *content* of an already-routed reference file
needs no action at all — it's read fresh from disk every request. See
`docs/archive/HANDOFF.md`'s "Adding new coverage" section for the full explanation of
which is which. It also re-reads `reviews.json` into the catalog snapshot
(waking the refresh worker when runtime reconciliation is on; no Prometheus
call happens on the request thread). It also drops the cached OpenSearch index
registry and loads `app/opensearch_catalog/index_registry.json` again, so a
registry edit takes effect without a restart; the response's
`opensearch_registry` field says `{"loaded": true, "patterns": [...]}` or
`{"loaded": false, "error": "..."}`. A broken registry does not undo the skill
reload, but every OpenSearch request fails closed until it is fixed.

## Reviewing newly discovered metrics

New metrics Prometheus exposes are never usable automatically: they enter
the catalog as `discovered_pending_review` and a person must approve or
reject them. Vendor `catalog.json` is never edited by any of this.

```bash
python -m scripts.reconcile_catalog            # read-only report (exit 1 = discovery failed)
python -m scripts.review_catalog list          # pending discoveries
python -m scripts.review_catalog approve NAME --category CATEGORY \
    --exporter node-exporter --reference-path references/node-exporter/cpu.md
python -m scripts.review_catalog reject NAME
python -m scripts.review_catalog clear NAME    # remove a decision (e.g. lift a rejection)
```

`approve` needs the category, exporter and an existing domain
`reference_path` from you (nothing is inferred from the name); the type
comes from Prometheus. Decisions go to `CATALOG_REVIEWS_PATH` (default
`app/catalog/reviews.json`; mount it on a volume in a container, or decisions
are lost on redeploy). A running server picks them up at the next refresh or
on `POST /api/v1/admin/reload-skill`.

| Setting | Default | Meaning |
|---|---|---|
| `CATALOG_RUNTIME_RECONCILIATION_ENABLED` | `false` | Background live discovery + reconciliation; also enables catalog-status validation |
| `CATALOG_RUNTIME_REFRESH_SECONDS` | `300` | Refresh interval |
| `CATALOG_REVIEWS_PATH` | `app/catalog/reviews.json` | Human-decision store |
| `CATALOG_DISCOVERY_INCLUDE_PATTERNS` / `_EXCLUDE_PATTERNS` | empty | JSON lists of globs limiting which new metrics enter the review queue, e.g. `["go_*","process_*"]` |

## Slingshot LinkDown correlation (opt-in)

A Slingshot LinkDown investigation uses the shared Router and staged query generation to resolve the neighbor, find overlapping
Slurm jobs, and examine stored port congestion samples. The feature defaults off. The runbook covers source-scope
assertions and settings. See the [correlation reference](docs/EVENT_CORRELATION.md) and the [correlation demo test](docs/CORRELATION_DEMO_TEST.md).

## What's implemented vs. pending

See `docs/archive/HANDOFF.md` for the full breakdown. Short version: the Prometheus path
and the OpenSearch path are both implemented end to end. OpenSearch questions
route to three registered log families (`fabric_health`, `controller_log`,
`ilo_events`; see `skills/references/opensearch-logs/`), are checked by a
deterministic guard that rejects rather than repairs, and return results with
metadata about exactness, partial results and redaction. Five questions that
one query cannot answer (switches that stopped sending heartbeats, before/after
an event, ingest lag, "fewer switches available than expected", recurring
faults) run as multi-step analyses. Logs from other sources, correlations
across families or with metrics, "unusually frequent" and failed logins come
back `unmapped`. Nothing has been verified against the real cluster yet: see
`docs/SMOKE_TEST.md`, and `docs/archive/currentstatus.md` for the plain-language tour.

`API_KEY` (header `X-API-Key`) and `CORS_ALLOW_ORIGINS` are enforced when set;
with `API_KEY` unset the service is open and logs a warning at startup.

Alert-rule CREATION (SKILL.md §12) is implemented end-to-end but disabled by
default (`ALERT_RULE_CREATION_ENABLED=false`) — see `.env.example`'s
`GRAFANA_*` block and `docs/archive/HANDOFF.md`'s "Alert Rule Creation" section before
turning it on. This does not extend to silencing, deleting, or modifying an
existing alert, which remains fully out of scope with no exception,
unaffected by this flag either way.
