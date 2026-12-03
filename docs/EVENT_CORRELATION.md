# Slingshot LinkDown correlation

This opt-in workflow selects a Slingshot edge-port LinkDown, resolves its neighbor through a time-valid topology fixture, finds overlapping Slurm jobs, and checks stored congestion samples for that port. A matched job is potentially affected. The event and telemetry leave failure, slowdown, and causation unestablished.

## Configuration

| Setting | Purpose |
| --- | --- |
| EVENT_CORRELATION_ENABLED | Defaults to false. Enables dedicated LinkDown investigations. Ordinary log listings and explanations use the general agent. |
| EVENT_CORRELATION_CLUSTER | Requested dataset scope. Defaults to training-cluster. |
| EVENT_CORRELATION_OPENSEARCH_CLUSTER | Required operator assertion for the dataset served by OPENSEARCH_URL, covering both slingshot_portstate and slurm_jobs-*. |
| EVENT_CORRELATION_PROMETHEUS_CLUSTER | Required independent operator assertion for the dataset served by PROMETHEUS_URL. |
| EVENT_CORRELATION_TOPOLOGY_PATH | Required local path to the topology JSON file. Use a path visible inside the process or container. |
| OPENSEARCH_URL and PROMETHEUS_URL | Existing HTTP endpoints. OpenSearch also uses OPENSEARCH_AUTH_USERNAME and OPENSEARCH_AUTH_PASSWORD when supplied. |
| PIPELINE_TIMEOUT_SECONDS | Overall time budget. Each source timeout is capped by the time remaining before the call. |

Point each URL at the intended single-cluster dataset and set its source assertion independently. An assertion is deployment metadata. The response records its provenance as operator_assertion with backend_observed false. If either scope is missing or differs from the requested scope, no source is contacted. The correlation queries carry no cluster field or label. Changing only EVENT_CORRELATION_CLUSTER cannot relabel evidence. Update the endpoint and its assertion together when moving a deployment.

The old evaluation-step and scrape-interval settings are obsolete. Source samples are read directly. The workflow checks feature configuration on an eligible request before opening either source.

The topology fixture can be an array or an object with a mappings array. Each mapping needs cluster, neighbor, node_geoname, slurm_node, slurm_server, valid_from, and valid_until. Its validity is checked at EventTimestamp using an inclusive start and exclusive end.

## Asking a question

Use an investigation such as:

- Which jobs were running during the Slingshot LinkDown at 2026-07-21T18:15:00Z, and was there congestion?
- Investigate the Slingshot LinkDown on port 'x1000c1r3j100p0' at 2026-07-21T18:15:00Z on switch x1000c1r3b0.

One ISO-8601 UTC timestamp ending in Z selects an exact EventTimestamp. Two select an inclusive search window. Use one exact identifier per port, switch, or neighbor selector. Single and double quotes are accepted. Malformed or conflicting explicit selectors return needs_clarification before source calls. If the search returns several distinct events, submit a new full question with the intended timestamp and selectors.

OpenSearch matches PortType edge and PortState LinkDown using EventTimestamp. The job query matches the mapped server_name and geoname and requires start_time <= EventTimestamp < end_time. It deduplicates job documents by server_name and job_id. The 200-document cap fails with incomplete_results if the exact total exceeds the returned documents. Safe pagination would need a consistent snapshot and a stable cursor across daily indices. The current workflow keeps the bounded query and withholds partial job findings.

## Prometheus source samples

The workflow sends an instant request to GET /api/v1/query.

~~~promql
congestion_rxcongestion_cassini_blockedpercentage{location="x1000c1r3j100p0"}[5m2ms]
~~~

The response matrix contains individual stored timestamps and values. Prometheus range selectors exclude their left boundary and store timestamps at millisecond precision. The workflow rounds the query instant up to the next millisecond when necessary and extends the selector by two milliseconds. Python then retains exactly EventTimestamp - 5 minutes <= sample_timestamp <= EventTimestamp and sample_value > 75. It retains the source label set, folds repeated identical samples by series and source timestamp, and rejects conflicting values at the same timestamp. Series remain distinct under the existing display redaction policy.

The result reports present_in_window when a matching series has stored samples in the exact interval. If none exceed 75, it says so. When no matching samples are returned for the window, congestion and the broader existence of a series are unknown. Malformed matrices, incompatible formats, warnings, and timeouts fail the metric stage. There is no evaluation-time fallback.

## Execution and deadlines

The result includes generated queries and the execution status of each stage. The request trace records OpenSearch mapping and search calls, the actual Prometheus expression and evaluation instant, and the outcome of each attempt. A Prometheus connection failure may be retried once with the same parameters while time remains. A failed required stage withholds the correlation findings.

An overall deadline returns HTTP 504 with its structured result, timed-out stage, and audit history. An already running blocking request can outlast the deadline. The workflow closes the trace and prevents that operation from advancing to a later stage or publishing a finished result.

## Reproducible synthetic demo

The checked-in fixtures include the topology, the mentor example, a job ending exactly at the event, a second port with a reading of exactly 75, and a port with no event.

From the repository root with project dependencies installed, run:

~~~powershell
python scripts/demo_event_correlation.py
~~~

This starts HTTP fixture handlers on loopback, sends requests through the real application API and clients, and asserts the positive correlation, the below-threshold result, and the empty event result. It uses in-process configuration and does not change the local environment file.

To send the same requests over HTTP, start:

~~~powershell
python scripts/demo_event_correlation.py --serve 8088
~~~

In another shell, run:

~~~powershell
$question = "Investigate Slingshot LinkDown on port 'x1000c1r3j100p0' at 2026-07-21T18:15:00Z"
$result = Invoke-RestMethod http://127.0.0.1:8088/api/v1/query -Method Post -ContentType application/json -Body (@{question=$question} | ConvertTo-Json)
if ($result.result.status -ne 'completed' -or $result.result.event_correlation.jobs[0].identity.job_id -ne '38646') { throw 'Unexpected positive result' }
$empty = $question.Replace('j100p0', 'j199p0')
$result = Invoke-RestMethod http://127.0.0.1:8088/api/v1/query -Method Post -ContentType application/json -Body (@{question=$empty} | ConvertTo-Json)
if ($result.result.status -ne 'no_event') { throw 'Expected an empty event result' }
~~~

To exercise a real backfilled Prometheus, set PROMETHEUS_DIR to the directory containing prometheus and promtool, then run python -m pytest tests/test_event_correlation_prometheus_live.py -q. That suite checks both time bounds and the subsecond spike against the binary. The demo and backfill suite use synthetic records. The existing simulator needs its own suitable index families, telemetry, and topology fixture before simulator integration can be verified.
