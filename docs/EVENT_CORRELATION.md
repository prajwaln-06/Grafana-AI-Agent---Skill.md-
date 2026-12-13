# Slingshot LinkDown correlation

This opt-in workflow selects a Slingshot edge-port LinkDown. For workload questions it resolves the neighbor through a time-valid topology mapping and finds overlapping Slurm jobs. For congestion questions it checks stored samples for the event's port. A matched job is potentially affected. The event and telemetry leave failure, slowdown, and causation unestablished.

## Configuration

| Setting | Purpose |
| --- | --- |
| EVENT_CORRELATION_ENABLED | Defaults to false. Makes LinkDown investigations available to the shared Router. |
| EVENT_CORRELATION_CLUSTER | Requested dataset scope. Defaults to training-cluster. |
| EVENT_CORRELATION_OPENSEARCH_CLUSTER | Required operator assertion for the dataset served by OPENSEARCH_URL, covering both slingshot_portstate and slurm_jobs-*. |
| EVENT_CORRELATION_PROMETHEUS_CLUSTER | Required independent operator assertion for the dataset served by PROMETHEUS_URL. |
| EVENT_CORRELATION_TOPOLOGY_PATH | Required local path to the topology JSON file. Use a path visible inside the process or container. |
| OPENSEARCH_URL and PROMETHEUS_URL | Existing HTTP endpoints. OpenSearch also uses OPENSEARCH_AUTH_USERNAME and OPENSEARCH_AUTH_PASSWORD when supplied. |
| PIPELINE_TIMEOUT_SECONDS | Overall time budget for routing, generation, and correlation execution. Per-call timeouts for stage generation and source requests fit within the remaining budget. |

Point each URL at the intended single-cluster dataset and set its source assertion independently. An assertion is deployment metadata. The response records its provenance as operator_assertion with backend_observed false. Before querying, the backend checks that every source selected by the Router asserts the requested cluster. The correlation queries carry no cluster field or label. Update the endpoint and its assertion together when moving a deployment.

The old evaluation-step and scrape-interval settings are obsolete. Source samples are read directly. The workflow checks feature configuration on an eligible request before opening either source.

The topology file can be an array or an object with a mappings array. Each mapping needs cluster, neighbor, node_geoname, slurm_node, slurm_server, valid_from, and valid_until. Its validity is checked at EventTimestamp using an inclusive start and exclusive end.

## Asking a question

Use an investigation such as:

- Which jobs were running during the Slingshot LinkDown at `<UTC event time>`, and was there congestion?
- Investigate the Slingshot LinkDown on port `<full port>` at `<UTC event time>` on switch `<switch>`.
- Which jobs were active for neighbor `<neighbor>` when the Slingshot edge link went down between `<UTC start>` and `<UTC end>`?

One ISO-8601 UTC timestamp ending in Z selects an exact EventTimestamp. Two select an inclusive search window. Use one exact identifier per port, switch, or neighbor selector. Single and double quotes are accepted. Malformed or conflicting explicit selectors return needs_clarification before source calls. If the search returns several distinct events, submit a new full question with the intended timestamp and selectors.

## Router, Generator, and Validator

For a normal question such as “How much memory is available?”, the Router selects the Node Exporter memory reference. The Generator uses the metric catalog and discovered labels to write an instant PromQL query. The Validator checks the query contract and the executor fetches the result from Prometheus. A normal OpenSearch read follows the same sequence with the index registry, live mapping, and DSL guard.

The shared Router selects the correlation skill, proposes the event time and selectors, and returns a source plan. The plan identifies the event reference and the evidence the question asks for. A question about both workload and congestion selects the Slurm and Prometheus references. The pipeline checks the proposed inputs and registered source references before querying. With correlation enabled, routing precedes ordinary cache lookup.

The Generator gets one source stage at a time, using the reference selected by the Router. It gets live field mappings for the OpenSearch stages and the metric catalog entry for Prometheus. Gemini writes the query body. The Validator checks the required filters, bounds, and shape without constructing a second query body. A rejected draft gets one repair attempt. Repeated rejection stops the stage with `query_validation_failed` before the rejected query reaches the backend.

Each next stage uses the evidence established by the previous stages. OpenSearch must identify one event before the configured topology can resolve its neighbor. The job query uses the resolved server and geoname. The metric query uses the exact port from the selected event. The evaluator rechecks the retrieved records and computes the assessment from the verified evidence.

OpenSearch matches PortType edge and PortState LinkDown using EventTimestamp. The job query matches the mapped server_name and geoname and requires start_time <= EventTimestamp < end_time. It deduplicates job documents by server_name and job_id. The 200-document cap fails with incomplete_results if the exact total exceeds the returned documents. Safe pagination would need a consistent snapshot and a stable cursor across daily indices. The current workflow keeps the bounded query and withholds partial job findings.

## Prometheus source samples

The workflow sends an instant request to GET /api/v1/query.

~~~promql
congestion_rxcongestion_cassini_blockedpercentage{location="x1000c4r1j24p1"}[5m2ms]
~~~

The response matrix contains individual stored timestamps and values. Prometheus range selectors exclude their left boundary and store timestamps at millisecond precision. The workflow rounds the query instant up to the next millisecond when necessary and extends the selector by two milliseconds. Python then retains exactly EventTimestamp - 5 minutes <= sample_timestamp <= EventTimestamp and sample_value > 75. It retains the source label set, folds repeated identical samples by series and source timestamp, and rejects conflicting values at the same timestamp. Series remain distinct under the existing display redaction policy.

The `metric_query` execution includes the in-window source points grouped by label set. `metric.series` contains the observations that exceeded 75. The result reports `present_in_window` when a matching series has stored samples in the exact interval. When no matching samples are returned for the window, congestion and the broader existence of a series are unknown. Malformed matrices, incompatible formats, warnings, and timeouts fail the metric stage. There is no evaluation-time fallback.

## Execution and deadlines

The result includes generated queries and the execution status of each stage. The request trace records OpenSearch mapping and search calls, the actual Prometheus expression and evaluation instant, and the outcome of each attempt. A Prometheus connection failure may be retried once with the same parameters while time remains. A failed required stage withholds the correlation findings.

An overall deadline returns HTTP 504 with its structured result, timed-out stage, and audit history. An already running blocking request can outlast the deadline. The workflow closes the trace and prevents that operation from advancing to a later stage or publishing a finished result.

The [correlation demo test](CORRELATION_DEMO_TEST.md) runs the seven Gemini questions against simulator-generated records in OpenSearch and samples scraped by Prometheus.
