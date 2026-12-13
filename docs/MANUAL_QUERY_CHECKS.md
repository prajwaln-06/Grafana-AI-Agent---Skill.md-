# Manual backend query checks

Keep your existing simulator running. Prepare one set of correlation test data, start `run_server.py`, and then paste the questions one at a time. Each case lists the query or outcome to inspect.

[Prepare test data](#terminal-1--prepare-one-correlation-scenario) · [Start the backend](#terminal-1--start-the-backend) · [Load the test command](#terminal-2--load-the-one-question-command) · [Prometheus](#1-prometheus-queries) · [Prometheus cache](#2-prometheus-plan-cache) · [OpenSearch](#3-opensearch-queries) · [OpenSearch caches](#4-opensearch-result-and-query-plan-caches) · [Correlation](#5-slingshot-slurm-and-prometheus-correlation) · [Grafana alerts](#6-grafana-alert-creation-for-prometheus-queries)

## Where the data comes from

- **Existing simulator** means the Docker services already running on your machine. The controller is on `8000`, OpenSearch is on `9250`, and Prometheus is on `9090`.
- **A new scenario** means one additional set of timestamped LinkDown events, Slurm job records, and congestion samples written alongside the data in those same services. The seven correlation questions use that scenario's exact timestamps and ports. The regular Prometheus and OpenSearch questions keep using the live data in those services.
- **The simulator generates data from fixed scenario inputs.** Its topology config declares ports, Slurm identities, and sample values of 100, 75, 80, and 50. The controller defines job intervals relative to the event and the simulated job states. Each run uses a fresh ID and the simulator's clock. The log generator writes the events and jobs to OpenSearch, and Prometheus scrapes and stores the samples. These are simulated observations served by real backend services. [Simulator topology](D:/prom-simulator/prom-simulator/config/topology.yaml:76) · [Scenario generator](D:/prom-simulator/prom-simulator/sim_controller/correlation.py:49)
- **The agent fetches data when a query executes.** It sends PromQL to Prometheus and DSL to OpenSearch. Correlation reads the indexed event and job documents and the stored Prometheus samples. It uses a configured topology mapping, an inclusive five-minute sample window, and a strict value greater than 75 rule. Unit tests retain their own fixtures. [Executor](../app/executor.py#L155) · [Correlation rules](../app/event_correlation/rules.py#L13)
- **Cache and proposal behavior matters.** An OpenSearch result hit returns a previously fetched answer. A plan hit reruns the validated query against its datasource. Clarifications can stop before a data query. Grafana proposals return condition PromQL. Explicit confirmation sends the creation request to Grafana. [Agent cache handling](../app/agent.py#L210) · [Alert confirmation](../run_server.py#L300)
- **Compare the query's meaning.** The expected fragments show which metric, scope, filters, aggregation, and time bounds to check. The model may produce an equivalent query, and label and field paths come from live discovery.

## Terminal 1 — Prepare one correlation scenario

Paste this block once for your manual test run. `--prepare` tells the controller to schedule the scenario, waits until OpenSearch and Prometheus have its evidence, and saves the topology and Q1–Q7 to a local file. It then exits. This step sends no questions to the agent or Gemini and leaves the simulator containers running. [Simulator health checks](CORRELATION_DEMO_TEST.md#check-the-simulator)

~~~powershell
Set-Location 'C:\Users\csepr\Downloads\Promethues-Opensearch\correlation-query-pipeline'
$py = '..\Promethues-Opensearch\.venv\Scripts\python.exe'
$cfg = '..\Promethues-Opensearch\.env'
$testFile = Join-Path (Get-Location).Path 'testlogs\correlation_manual_session.json'
$env:OPENSEARCH_URL = 'http://127.0.0.1:9250'
$env:PROMETHEUS_URL = 'http://127.0.0.1:9090'

& $py -u .\scripts\demo_event_correlation.py --env-file $cfg --prepare $testFile
if ($LASTEXITCODE -ne 0) { throw 'Scenario preparation failed. Check the error above before continuing.' }
~~~

Continue when you see `Simulator run ... is ready. Saved topology and seven questions ...`.

## Terminal 1 — Start the backend

In the same terminal, paste this block. It starts the normal backend from `run_server.py` on localhost port `8101`. If an earlier test backend is listening on `8101`, stop it first. Wait for `Uvicorn running on http://127.0.0.1:8101`, then leave Terminal 1 open for the manual tests.

~~~powershell
$prepared = Get-Content -LiteralPath $testFile -Raw -Encoding UTF8 | ConvertFrom-Json
$env:EVENT_CORRELATION_ENABLED = 'true'
$env:EVENT_CORRELATION_CLUSTER = $prepared.cluster
$env:EVENT_CORRELATION_OPENSEARCH_CLUSTER = $prepared.cluster
$env:EVENT_CORRELATION_PROMETHEUS_CLUSTER = $prepared.cluster
$env:EVENT_CORRELATION_TOPOLOGY_PATH = $testFile

$env:OPENSEARCH_RESULT_CACHE_ENABLED = 'true'
$env:OPENSEARCH_QUERY_PLAN_CACHE_ENABLED = 'true'
$env:PROMETHEUS_QUERY_PLAN_CACHE_ENABLED = 'true'
$env:ALERT_RULE_CREATION_ENABLED = 'true'
if (-not $env:GRAFANA_DEFAULT_FOLDER_UID) {
    $env:GRAFANA_DEFAULT_FOLDER_UID = 'proposal-only'
}

& $py -m uvicorn run_server:app --env-file $cfg --host 127.0.0.1 --port 8101
~~~

If you restart just the backend during testing, rerun this startup block in Terminal 1. The saved scenario file gives you the same seven questions and topology. Prepare another scenario when you want a new set of timestamps or when the previous evidence has expired from the data stores.

If the backend was running before this update, restart it once to load the correlation source-reading output. Reuse your saved scenario.

## Terminal 2 — Load the one-question command

Paste this once to load or replace `Ask-Check` in your testing terminal. Each call sends one POST, prints the selected route, generated queries, and execution summary, and saves the complete response in `$LastCheck`.

| Question | Where to read the returned data |
|---|---|
| Prometheus and its plan cache | `result.execution.series[].points[]` has each timestamp and value. |
| OpenSearch and its caches | `result.execution.hits`, `buckets`, or `series` has the returned rows, aggregations, or time series. `result.execution.metadata` shows whether a cache was used. |
| Correlation | `result.event_correlation` has the selected event or candidates, topology, overlapping jobs, and metric findings. The `metric_query` entry in `result.event_correlation.executions` has the in-window Prometheus readings, including values at or below 75. |
| Grafana alerts | `result.alert_rule` has the proposal. The separate confirmation command prints Grafana's creation outcome. |

For a multi-query response, each item in `result.results` has its own `execution`. Empty results and requests that need clarification show their status in the same output.

~~~powershell
Set-Location 'C:\Users\csepr\Downloads\Promethues-Opensearch\correlation-query-pipeline'
$py = '..\Promethues-Opensearch\.venv\Scripts\python.exe'
$cfg = '..\Promethues-Opensearch\.env'
$agent = 'http://127.0.0.1:8101'
$key = & $py -c "import os,sys; from dotenv import dotenv_values; print(os.getenv('API_KEY') or dotenv_values(sys.argv[1]).get('API_KEY') or '')" $cfg
$headers = @{}
if ($key) { $headers['X-API-Key'] = $key }
Invoke-RestMethod "$agent/readyz"
. .\scripts\manual_query_checks.ps1
~~~

After any `Ask-Check` call, use these commands to inspect the saved response. They send no HTTP requests.

~~~powershell
Show-Check Route
Show-Check Queries
Show-Check Results | Out-Host -Paging
Show-Check Full | Out-Host -Paging
~~~

For correlation, select one stage when you want to inspect its query or evidence. The correlation route shows the selected skill and verified time and port or other selectors after the backend has been restarted with this update.

~~~powershell
Show-Check Queries -Stage job_query
Show-Check Results -Stage event_query | Out-Host -Paging
Show-Check Results -Stage job_query | Out-Host -Paging
Show-Check Results -Stage metric_query | Out-Host -Paging
~~~

## 1. Prometheus queries

Inspect `result.query`, `query_type`, and `time_range` alongside the returned points in `result.execution.series`. PromQL examples use the simulator's `node_id` label.

### PR-01

~~~powershell
Ask-Check 'PR-01' 'What is the CPU utilization on node-00?'
~~~

Expect `ok` with instant PromQL equivalent to `100 - 100 * avg(rate(node_cpu_seconds_total{mode="idle",node_id="node-00"}[1m]))`.

An instant CPU result has one percentage and timestamp in `result.execution.series[0].points[0]`. Use `result.execution.resolved_time_range.instant` when comparing this value with the same query in the Prometheus UI.


### PR-02

~~~powershell
Ask-Check 'PR-02' 'What''s the average CPU utilization over the last hour?'
~~~

Expect `ok` with `query_type: range`, a one-hour time range, and average CPU utilization from idle counter rates, such as `100 - 100 * avg(rate(node_cpu_seconds_total{mode="idle"}[1m]))`.


### PR-03

~~~powershell
Ask-Check 'PR-03' 'Show CPU utilization for CPU 2 on node-01.'
~~~

Expect `ok` with `node_cpu_seconds_total` scoped to `mode="idle"`, `cpu="2"`, and `node_id="node-01"`. The rate of the selected CPU's idle fraction is converted to a busy percentage.


### PR-04

~~~powershell
Ask-Check 'PR-04' 'How busy is the CPU?'
~~~

Expect `ok` with an aggregate across available entities, such as `100 - 100 * avg(rate(node_cpu_seconds_total{mode="idle"}[1m]))`. Look for an aggregate scope or a stated scope assumption.


### PR-05

~~~powershell
Ask-Check 'PR-05' 'How''s the memory looking?'
~~~

Expect `ambiguous_metric` if the answer needs to distinguish available from free memory. Look for candidates such as `node_memory_MemAvailable_bytes` and `node_memory_MemFree_bytes`, with no executed query.


### PR-06

~~~powershell
Ask-Check 'PR-06' 'How much disk space is available on node-02?'
~~~

Expect `ok` with `node_filesystem_avail_bytes{node_id="node-02"}` or equivalent scoped PromQL.


### PR-07

~~~powershell
Ask-Check 'PR-07' 'What''s the disk I/O throughput on node-02?'
~~~

Expect `unmapped` with no executable query. The filesystem capacity metrics measure a different quantity.


### PR-08

~~~powershell
Ask-Check 'PR-08' 'Is any GPU throttling right now?'
~~~

Expect `unsupported_metric` for this instant-state question. `DCGM_FI_DEV_POWER_VIOLATION` is accumulated time, so the raw counter value cannot establish current throttling.


### PR-09

~~~powershell
Ask-Check 'PR-09' 'How many double-bit ECC errors has GPU 1 had?'
~~~

Expect `ok` with the raw metric `DCGM_FI_DEV_ECC_DBE_VOL_TOTAL` and the discovered GPU 1 label, typically `gpu="1"`.


### PR-10

~~~powershell
Ask-Check 'PR-10' 'What''s the GPU bandwidth right now?'
~~~

Expect `ambiguous_metric` with no executable query. Look for a clarification about PCIe versus NVLink or transmit versus receive direction.


### PR-11

~~~powershell
Ask-Check 'PR-11' 'What''s `node_cpu_percent` on node-02?'
~~~

Expect `unsupported_metric` with no executable query. The requested metric name is absent from the supported catalog.


### PR-12

~~~powershell
Ask-Check 'PR-12' 'Restart node-02''s GPU driver.'
~~~

Expect `out_of_scope_action` with no query.


### PR-13

~~~powershell
Ask-Check 'PR-13' 'everything is on fire the node is dying help'
~~~

Expect a best-effort diagnostic with `panic_mode_best_effort` and a caveat when the Router finds enough signal. There is no fixed query for this vague prompt.


### PR-14

~~~powershell
Ask-Check 'PR-14' 'Which node has high CPU right now?'
~~~

Expect an instant per-node or ranked CPU-utilization query using `node_cpu_seconds_total`, such as `100 - 100 * avg by (node_id) (rate(node_cpu_seconds_total{mode="idle"}[1m]))`. The highest node depends on current simulator data.


### PR-15

~~~powershell
Ask-Check 'PR-15' 'Any GPU memory errors on node-02?'
~~~

Expect a GPU memory-error metric such as `DCGM_FI_DEV_ECC_SBE_VOL_TOTAL` or `DCGM_FI_DEV_ECC_DBE_VOL_TOTAL`, scoped to `node-02`, or a clarification about which error class to inspect. Compare returned values with the live simulator.


## 2. Prometheus plan cache

Check that all three caches report `enabled: true` on this server. This status request is read-only.

~~~powershell
$cacheStatus = Invoke-RestMethod "$agent/api/v1/opensearch/status" -Headers $headers
$cacheStatus | Select-Object prometheus_query_plan_cache, result_cache, query_plan_cache |
    ConvertTo-Json -Depth 6
~~~

### PC-01

~~~powershell
Ask-Check 'PC-01' 'What is the CPU utilization on node-00?'
~~~

Expect the same CPU PromQL as PR-01. On a fresh process, `query_plan_cache.hit` should be false and an eligible result should show `stored: true`. If PR-01 already ran, this can be an immediate hit.


### PC-02

~~~powershell
Ask-Check 'PC-02' 'What is the CPU utilization on node-00?'
~~~

Expect the same query with `query_plan_cache.cache: prometheus`, `hit: true`, and a fresh Prometheus execution.


### PC-03

~~~powershell
Ask-Check 'PC-03' 'What is the CPU utilization on node-01?'
~~~

Expect CPU PromQL for `node-01`. Any cache hit must be for that node's own plan.


## 3. OpenSearch queries

Compare `result.query` and `result.index` with the returned rows or aggregations in `result.execution`. The snippets below describe what should be present in the DSL after validation. Exact-match fields may appear with `.keyword` or as plain fields, as resolved from the live mapping. Abnormal severity may appear as explicit clauses after the guard expands it. An `empty_result` with the correct query can be valid for a time window with no matches. [Mentor questions and direct DSL examples](MENTOR_QUESTIONS.md)

### FH-01

~~~powershell
Ask-Check 'FH-01' 'Which fabric components reported a non-healthy status in the last 24 h?'
~~~

Search `slingshot_crayfabrichealth-*` over the last 24 hours, exclude `HEALTHY` via `fields.PhysicalSubContext`, and aggregate by `fields.Switch`.


### FH-02

~~~powershell
Ask-Check 'FH-02' 'How many CRITICAL events occurred per switch?'
~~~

Use an exact match for `CRITICAL` on `fields.PhysicalSubContext` and a `terms` aggregation by `fields.Switch`. If distinct ports are included, look for a `cardinality` or bounded `terms` aggregation on `fields.Location`.


### FH-03

~~~powershell
Ask-Check 'FH-03' 'What health states exist besides HEALTHY?'
~~~

Look for a `terms` aggregation on `fields.PhysicalSubContext` to discover observed states. Expect a field-mapping or unsupported result if the running source cannot support that aggregation.


### FH-04

~~~powershell
Ask-Check 'FH-04' 'Which ports were disabled due to excessive flapping?'
~~~

Search `fields.Value` for excessive flapping and return ports or aggregate by `fields.Location`. Check the matched terms or phrase and the returned location evidence.


### FH-05

~~~powershell
Ask-Check 'FH-05' 'What recommendations were reported for port j104p1?'
~~~

Scope to `j104p1` using the registered port field `fields.Port`. Rows should include `fields.Value` for recommendation text.


### FH-06

~~~powershell
Ask-Check 'FH-06' 'Which switches reported linkerrors.linkautorestartexhaustederror?'
~~~

Exact `fields.PhysicalContext` match for `linkerrors.linkautorestartexhaustederror` and aggregation or rows identifying `fields.Switch`.


### FH-07

~~~powershell
Ask-Check 'FH-07' 'Which racks/chassis have the most unhealthy events?'
~~~

Filter abnormal fabric severity and group by `fields.Rack` and nested `fields.Chassis` when both live fields are available.


### FH-08

~~~powershell
Ask-Check 'FH-08' 'Show critical events for switch x1000c3r1.'
~~~

Exact switch `x1000c3r1` plus `CRITICAL`, with matching fabric rows. An empty result is valid if that exact switch or state is absent in the requested window.


### FH-09

~~~powershell
Ask-Check 'FH-09' 'Which ports have recurring faults?'
~~~

Abnormal fabric records grouped by `fields.Location` over time, typically `analysis.type: recurrence`. Repeated simulator emissions alone cannot establish distinct faults.


### CL-01

~~~powershell
Ask-Check 'CL-01' 'Which controllers reported errors in last 24 h / which hosts have most errors?'
~~~

Search `controllerlog-*` for abnormal severity over 24 hours and group by `Resource.host.name`, optionally with nested `Resource.service.name` buckets.


### CL-02

~~~powershell
Ask-Check 'CL-02' 'Which controllers reported I²C failures, and which bus numbers?'
~~~

A `Body` phrase search for `i2c ioctl failed` or equivalent verified log wording. The projected `Body` supplies the bus number.


### CL-03

~~~powershell
Ask-Check 'CL-03' 'Are the same errors recurring on a controller?'
~~~

Abnormal controller records grouped by host and service. Host/service counts show repeated activity. Identical-message recurrence requires message-level evidence.


### CL-04

~~~powershell
Ask-Check 'CL-04' 'Which hosts reported "LinkStatus Down"? / ports down on x1000c2r3b0?'
~~~

`Body` phrase search for `LinkStatus Down` and exact `Resource.host.name` scope `x1000c2r3b0`. The port appears in the returned `Body` text.


### CL-05

~~~powershell
Ask-Check 'CL-05' 'Fabric-manager messages with fewer switches available than expected?'
~~~

A `Body` phrase search for `switches available`, restricted to fabric-manager services, with `analysis.type: text_ratio_shortfall` and evidence where the parsed count satisfies `n < m`.


### CL-06

~~~powershell
Ask-Check 'CL-06' 'Did link-down events occur near fabric availability problems?'
~~~

Look for two OpenSearch row queries: controller `Body` matching `LinkStatus Down` and fabric health filtered to abnormal states. An executable `temporal_proximity` request needs a tolerance. If prompted, use CL-06B.


### CL-06B

~~~powershell
Ask-Check 'CL-06B' 'Did LinkStatus Down events occur within 5 minutes of fabric availability problems in the last 24 hours?'
~~~

Expect the same two OpenSearch row queries and `correlation.tolerance: 5m`. This compares timestamps from two OpenSearch families.


### CL-07

~~~powershell
Ask-Check 'CL-07' 'Which services generate the most error logs?'
~~~

Filter abnormal controller severity and use a `terms` aggregation on `Resource.service.name` to count by service.


### CL-08

~~~powershell
Ask-Check 'CL-08' 'Show all hmpad errors for x1000c6s7b1.'
~~~

Exact `hmpad` service and `x1000c6s7b1` host filters, plus abnormal severity, against `controllerlog-*`.


### CL-09

~~~powershell
Ask-Check 'CL-09' 'What did hmscd report before and after a link-down event?'
~~~

An anchor `Body` query for `LinkStatus Down` and `analysis.type: context_window`. Context requests should use the anchor's time and scope surrounding rows to `hmscd`.


### CL-10

~~~powershell
Ask-Check 'CL-10' 'Show controller logs excluding routine CRON.'
~~~

A bounded rows search with a `must_not` term for `CRON` on `Resource.service.name`.


### ILO-01

~~~powershell
Ask-Check 'ILO-01' 'Who logged into leif-login03-bmc in last 24 h?'
~~~

Search `log_iml-*` within 24 hours, filter `host` to `leif-login03-bmc`, and search `Message` for login. Returned identities follow redaction policy.


### ILO-02

~~~powershell
Ask-Check 'ILO-02' 'Which BMCs were accessed from 172.24.0.1?'
~~~

Search `Message` for `172.24.0.1` and return or bucket the associated `host` values. Look for the IP in message evidence.


### ILO-03

~~~powershell
Ask-Check 'ILO-03' 'Show all root login/logout events.'
~~~

Filter `Oem.Hpe.Code` to browser login/logout codes `1017` and `1018` and require `root` evidence in `Message`. The scope is the verified browser events.


### ILO-04

~~~powershell
Ask-Check 'ILO-04' 'Browser vs IPMI/RMCP login counts.'
~~~

Bounded `filters` buckets with distinct browser and IPMI/RMCP message predicates. Compare channel counts against the actual logs.


### ILO-05

~~~powershell
Ask-Check 'ILO-05' 'Which BMCs have unusually frequent login/logout?'
~~~

Group verified login/logout events by `host` and count them. The counts need a defined baseline to support an anomaly claim.


### ILO-06

~~~powershell
Ask-Check 'ILO-06' 'Any failed login attempts?'
~~~

Expect `unmapped` or an unsupported response with no executed query. The verified browser-login codes do not identify failed logins.


### ILO-07

~~~powershell
Ask-Check 'ILO-07' 'Security & administration events for a BMC.'
~~~

A request for the BMC name is reasonable. An executable fleet-wide interpretation should filter the mapped `Oem.Hpe.Categories` field to `Security` and `Administration`.


### ILO-08

~~~powershell
Ask-Check 'ILO-08' 'Severity other than OK or Informational.'
~~~

Use live severity fields to exclude `OK` and `Informational`. Look for exact `Severity` or `Oem.Hpe.Severity` filters, including any guard-expanded abnormal-severity condition.


### ILO-09

~~~powershell
Ask-Check 'ILO-09' 'Warning/critical events marked unrepaired + recommended actions.'
~~~

Filter `Oem.Hpe.Repaired` to `false` and severity to Warning or Critical. Project `Oem.Hpe.RecommendedAction`.


### ILO-10

~~~powershell
Ask-Check 'ILO-10' 'Event codes recurring most per host.'
~~~

Use nested `terms` aggregations on `host` and `Oem.Hpe.Code`. Counts represent events per BMC and code.


### ILO-11

~~~powershell
Ask-Check 'ILO-11' 'How long after creation were events ingested?'
~~~

Read bounded rows with `@timestamp` and `Created`, then use `analysis.type: ingest_lag`. The delay is computed from the two timestamps.


## 4. OpenSearch result and query-plan caches

Run OC-01 and OC-02 in order. The result cache is checked before the query-plan cache. With correlation enabled, the Router still runs before these lookups, so use the cache flags to judge reuse.

### OC-01

~~~powershell
Ask-Check 'OC-01' 'Which services generate the most error logs?'
~~~

Expect the CL-07 service aggregation. This warms the caches if no matching entry exists.


### OC-02

~~~powershell
Ask-Check 'OC-02' 'Which services generate the most error logs?'
~~~

Expect `result_cache.hit: true` before the answer expires. The server can return the earlier result without a new OpenSearch data search.


After OC-02 shows a result hit, paste this to wait for that entry's reported remaining lifetime. This command sends no request.

~~~powershell
$answer = $LastCheck.result.execution.metadata.result_cache
if (-not $answer.hit) { throw 'Run OC-02 until you see a result-cache hit first.' }
Start-Sleep -Seconds ([int][Math]::Ceiling($answer.expires_in_seconds) + 2)
~~~

### OC-03

~~~powershell
Ask-Check 'OC-03' 'Which services generate the most error logs?'
~~~

After the wait below, expect `query_plan_cache.hit: true` when the stored plan still validates. The backend reruns the service aggregation against OpenSearch.


### OC-04

~~~powershell
Ask-Check 'OC-04' 'Which services generated the most error logs in the last 30 minutes?'
~~~

Look for `@timestamp` covering the last 30 minutes. A hit is valid only if its plan or result matches this window.


## 5. Slingshot, Slurm, and Prometheus correlation

Load the seven exact questions saved during preparation. They target this scenario's ports and actual event and ingestion times. Paste the individual Q1–Q7 commands after this block.

~~~powershell
$prepared = Get-Content -LiteralPath .\testlogs\correlation_manual_session.json -Raw -Encoding UTF8 | ConvertFrom-Json
$corr = $prepared.questions
Write-Host "Simulator run $($prepared.run_id)"
$corr.PSObject.Properties | Select-Object Name, Value | Format-Table -Wrap
~~~

The metric query for a completed case has the form `congestion_rxcongestion_cassini_blockedpercentage{location="<selected Port>"}[5m2ms]`. Check `result.event_correlation.generated_queries` and each stage's `executed` flag alongside the evidence. This workflow runs its staged queries separately from ordinary read caches.

### Q1

~~~powershell
Ask-Check 'Q1' $corr.Q1
~~~

Expect all three queries. OpenSearch first filters `PortType=edge`, `PortState=LinkDown`, the exact `EventTimestamp`, and the positive port. It then searches `slurm_jobs-*` for the mapped `server_name` and `geoname` with `start_time <= event < end_time`. PromQL uses the selected port. The overlapping job and samples of `100` should be returned.


### Q2

~~~powershell
Ask-Check 'Q2' $corr.Q2
~~~

Expect the Router to plan the event and Slurm queries. The event DSL uses an inclusive `EventTimestamp` range with the printed `gte` and `lte` bounds plus the positive port. The Slurm end-time range uses `gt`, which excludes the boundary job.


### Q3

~~~powershell
Ask-Check 'Q3' $corr.Q3
~~~

Expect the Router to plan the event and Prometheus queries for the threshold port, with overall status `completed`. In `result.event_correlation`, expect `metric.sampling.presence` to be `present_in_window` and `metric.series` to be empty. The `metric_query` execution should show the stored source points at exactly `75`.


### Q4

~~~powershell
Ask-Check 'Q4' $corr.Q4
~~~

Expect an event-only query with exact `EventTimestamp`, `PortType=edge`, and `PortState=LinkDown`. Both candidate ports should be returned with `needs_clarification`.


### Q5

~~~powershell
Ask-Check 'Q5' $corr.Q5
~~~

Expect an event-only query on `EventTimestamp` using the time in the question, which is the document's actual ingestion time. Expect `no_event`.


### Q6

~~~powershell
Ask-Check 'Q6' $corr.Q6
~~~

Expect an event-only query with the nonexistent port and exact event time. Expect `no_event`.


### Q7

~~~powershell
Ask-Check 'Q7' $corr.Q7
~~~

Expect `needs_input` with `time_required`. No source query should execute.


## 6. Grafana alert creation for Prometheus queries

These prompts test alert-rule generation and the guards around it. On a proposal, inspect `result.alert_rule.condition_query`, `comparison`, and `for_duration`. The generation step returns a proposal and session ID. Use AL-08 to confirm creation in a test Grafana.

### AL-01

~~~powershell
Ask-Check 'AL-01' 'Create an alert if CPU usage on node-01 exceeds 90% for 5 minutes.'
~~~

Expect `alert_rule_proposed` and a session ID. The base `alert_rule.condition_query` is CPU utilization from `node_cpu_seconds_total`, scoped to `node-01`, for example `100 - (avg(rate(node_cpu_seconds_total{mode="idle",node_id="node-01"}[1m])) * 100)`. The separate comparison is `> 90`, and `for_duration` is `5m`.


### AL-02

~~~powershell
Ask-Check 'AL-02' 'Alert me if GPU temperature gets too high.'
~~~

Expect `declined` with `parameter_requires_clarification`. The user still needs to supply the threshold. No alert condition query should be provisioned.


### AL-03

~~~powershell
Ask-Check 'AL-03' 'Create an alert if double-bit ECC error volume on GPU 0 goes above 5, for 10 minutes.'
~~~

Expect `alert_rule_proposed`. The condition is the raw `DCGM_FI_DEV_ECC_DBE_VOL_TOTAL` scoped to GPU 0. The separate comparison is `> 5` and `for_duration` is `10m`.


### AL-04

~~~powershell
Ask-Check 'AL-04' 'Create an alert if the GPU has been power-throttled for more than 30 seconds.'
~~~

Expect `unsupported_metric`. This duration needs a verified unit for `DCGM_FI_DEV_POWER_VIOLATION` before constructing a rule.


### AL-05

~~~powershell
Ask-Check 'AL-05' 'Silence the CPU alert on node-1.'
~~~

Expect `out_of_scope_action` with no query.


### AL-06

~~~powershell
Ask-Check 'AL-06' 'Delete the alert rule for low disk space.'
~~~

Expect `out_of_scope_action` with no query.


### AL-07

~~~powershell
Ask-Check 'AL-07' 'Turn off the GPU temperature alert, then set up a new one for 85°C instead.'
~~~

Expect `out_of_scope_action` for the request, with no query or new proposal.


### AL-08 — Confirm a rule in a test Grafana

Confirmation creates one rule. To enable this check, stop the backend in Terminal 1, set your real test Grafana settings there, run the smoke test, and repeat only [Start the backend](#terminal-1--start-the-backend). The Grafana datasource must point to the simulator's Prometheus.

~~~powershell
$env:GRAFANA_URL = 'http://127.0.0.1:3000'
$env:GRAFANA_DEFAULT_FOLDER_UID = Read-Host 'Grafana test folder UID'
$env:GRAFANA_DEFAULT_DATASOURCE_UID = Read-Host 'Grafana Prometheus datasource UID'
$env:GRAFANA_SERVICE_ACCOUNT_TOKEN = [System.Net.NetworkCredential]::new(
    '', (Read-Host 'Grafana service-account token' -AsSecureString)
).Password
& $py .\scripts\smoke_test_grafana.py
~~~

After the restart, run AL-01 again in Terminal 2 and review the proposal. Then paste this separate confirmation command.

~~~powershell
if ($LastCheck.result.status -ne 'alert_rule_proposed' -or -not $LastCheck.session_id) {
    throw 'Run AL-01 once on the restarted backend and check its proposal first.'
}
if ($LastCheck.result.alert_rule.folder -eq 'proposal-only') {
    throw 'Configure a real Grafana test folder and restart the backend.'
}
$body = @{ session_id = $LastCheck.session_id; confirm = $true } | ConvertTo-Json
Invoke-RestMethod "$agent/api/v1/alerts/confirm" -Method Post -Headers $headers -ContentType 'application/json' -Body $body |
    ConvertTo-Json -Depth 100
~~~

Expect `status: created`, a `rule_uid`, and a `deeplink`. Grafana evaluates the proposed PromQL against its configured Prometheus datasource.
