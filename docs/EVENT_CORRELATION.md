# Slingshot LinkDown → Slurm job / port-congestion correlation

An opt-in workflow that takes one edge-port `LinkDown` event from `slingshot_portstate`, maps its `Neighbor` to a
Slurm node through a topology mapping, lists the Slurm jobs that overlapped the event on that node, and looks for
elevated congestion on the same port in the five minutes before the event. It never states that a job failed or
slowed down: jobs are reported only as **"Potentially affected"**.

## Rules implemented (from the event-correlation specification)

| Rule | Implementation |
|---|---|
| Event = edge-port `LinkDown`, time = `EventTimestamp` (not `@timestamp`) | `event_query.py` |
| Topology mapping valid when `valid_from <= T < valid_until`; `Neighbor` is never rewritten (removing `h0` is not a fallback) | `topology.py` |
| Job overlap `start_time <= T < end_time`, matched on mapped `slurm_server` and `geoname`; jobs de-duplicated by `(server_name, job_id)` | `job_query.py`, `rules.py` |
| Metric `congestion_rxcongestion_cassini_blockedpercentage{location="<Port>"} > 75` (strictly), window `T-5min … T` inclusive | `metric_query.py` |
| Metric `switch` label is never equated with the event `Switch`; no cluster field/label is invented (cluster is dataset metadata) | `metric_query.py`, `dataset.py` |

## Enabling it

The workflow is **off by default**. With it off, every question takes the existing pipeline exactly as before.

| Setting (env var) | Default | Meaning |
|---|---|---|
| `EVENT_CORRELATION_ENABLED` | `false` | Route explicit Slingshot LinkDown questions to this workflow. |
| `EVENT_CORRELATION_CLUSTER` | `training-cluster` | Dataset scope (metadata only). |
| `EVENT_CORRELATION_TOPOLOGY_PATH` | empty | JSON file of topology mapping rows. Empty ⇒ the workflow answers "not configured" and runs no query. |
| `EVENT_CORRELATION_METRIC_STEP_SECONDS` | `1` | Range-query step; must divide 300. |
| `EVENT_CORRELATION_SCRAPE_INTERVAL_SECONDS` | unset | If known, coarser steps are rejected and results are no longer labelled "scrape interval not confirmed". |

OpenSearch and Prometheus endpoints/credentials are the existing `OPENSEARCH_*` / `PROMETHEUS_*` settings; no new client is used.

Topology file: a JSON list of rows, e.g.

```json
[{"cluster": "training-cluster", "neighbor": "x1000c1s0b0n1h0", "node_geoname": "x1000c1s0b0n1",
  "slurm_node": "nid033", "slurm_server": "training-wlm",
  "valid_from": "2026-07-21T00:00:00Z", "valid_until": "2026-07-22T00:00:00Z"}]
```

The OpenSearch index patterns used (`slingshot_portstate`, `slurm_jobs-*`) come from
`app/event_correlation/index_registry.json`.

## Asking

A question is routed only if it names **both** Slingshot and a LinkDown (`linkdown`, `link down`, `link-down`)
**and** carries the event time as ISO-8601 UTC (`…Z`):

* one timestamp → exactly that `EventTimestamp`;
* two timestamps → the inclusive window between them;
* no time, more than two, an invalid or inverted one → the response asks for the time and **nothing is queried**.

Add `port <Port>` or `neighbor <Neighbor>` to narrow the search. One event per request: if the window contains
several events, the response lists them and asks which one (`needs_clarification`); none is picked silently.

Examples:

* `Which jobs were affected by the Slingshot LinkDown at 2026-07-21T18:15:00Z?`
* `Slingshot LinkDown between 2026-07-21T18:00:00Z and 2026-07-21T19:00:00Z on port x1000c1r3j100p0`

## Response

The agent returns `{"result": {...}}` with `mode: "event_correlation"`, `status`
(`completed | no_event | needs_clarification | incomplete | topology_unresolved | stage_failed`, or `needs_input` /
`not_configured` when nothing could be run), an `execution` block (`execution_status` from the existing enum, plus
the generated queries and whether each was actually executed), the structured `event_correlation` evidence, and a
`text` rendering. If any stage fails, findings are withheld (no partial correlation) and the failure is reported
as an error, distinct from a valid empty result.

## Running the tests

```bash
python3 -m pytest tests/test_event_correlation_*.py -q     # workflow tests (no network)
python3 -m pytest tests -q                                 # full suite
# optional: verify Prometheus query semantics against a real binary (skipped when unset)
PROMETHEUS_DIR=/path/to/prometheus-3.5.0.linux-amd64 python3 -m pytest tests/test_event_correlation_prometheus_live.py -q
python3 scripts/generate_env_example.py --check            # .env.example matches Settings
```

All workflow tests use in-memory stand-ins for OpenSearch and Prometheus and synthetic documents; none contacts a
real cluster or the simulator.

## Manual simulator integration (not yet performed)

The simulator was not available while this was built; nothing here has been run against it. To verify:

1. Point `OPENSEARCH_URL` / `PROMETHEUS_URL` (and credentials) at the simulator; set
   `EVENT_CORRELATION_ENABLED=true` and `EVENT_CORRELATION_TOPOLOGY_PATH` to a mapping file for the simulator's neighbors.
2. Confirm the real mappings: `slingshot_portstate` and `slurm_jobs-*` field names, and whether the fields are
   keyword or `text` with `.keyword` (the code reads the mapping and picks the filterable form).
3. Confirm the metric carries a `location` label equal to the complete `Port` value, and that the backend accepts
   `timestamp(...)`. If it does not, results are explicitly downgraded to evaluation-time evidence.
4. Find one real LinkDown `EventTimestamp` and ask the question above with that timestamp. Compare the printed
   "Generated queries" with what was executed, and the matched jobs with a manual Slurm query.
5. Set `EVENT_CORRELATION_SCRAPE_INTERVAL_SECONDS` to the simulator's scrape interval (visible at
   Prometheus `/api/v1/status/config`) and repeat.
6. Check the negative paths: a timestamp with no event, a neighbor missing from the mapping file, and an
   unreachable endpoint (each must produce a distinct, explicit status).

## Known limitations

* Topology comes from a local fixture file; there is no live topology source.
* One event per request; multi-event correlation is structured for but not implemented.
* The backend's scrape interval is not read automatically (the existing Prometheus client does not expose it).
* Job impact is never established; only temporal and node overlap is evidenced.
