# Slingshot LinkDown correlation

Select this skill for a read-only investigation of a Slingshot edge link going down, including requests for the jobs running on the connected node or congestion on the affected port. Ordinary log listing, metric lookup, and general OpenSearch time-proximity queries use their own routing rows.

## Evidence and dependencies

- **Event query.** Select the [Slingshot port-state reference](opensearch-logs/slingshot-portstate.md) to identify one event using `EventTimestamp`, `PortType = edge`, `PortState = LinkDown`, and the explicit event selectors. A time window is inclusive. Ask for a narrower selection when several distinct events match.
- **Workload evidence.** Select the [Slurm jobs reference](opensearch-logs/slurm-jobs.md) when the user asks about jobs or workload impact. The backend resolves the event's `Neighbor` to the Slurm server and node geoname using a mapping valid at `EventTimestamp`. Generate the job search using those values and the event time. The backend checks `start_time <= EventTimestamp < end_time` and deduplicates by `(server_name, job_id)`.
- **Congestion evidence.** Select the metric reference below when the user asks about congestion. Generate the query from the event's full `Port` and the supplied catalog metric. The backend applies the inclusive five-minute window and the exercise threshold of `value > 75` to the stored samples.

## Metric query generation

The correlation metric catalog supplies `congestion_rxcongestion_cassini_blockedpercentage` and its label metadata. Generate one bare PromQL range-vector selector for an instant query. Use the supplied `metric`, `label`, `location`, and `selector_window`. Escape backslashes and double quotes in the label value. Copy the selector window exactly. The executor binds the event-derived instant and the evaluator applies the exact sample window and threshold.

For example, a selected event on port `x1000c1r3j100p0` yields:

```promql
congestion_rxcongestion_cassini_blockedpercentage{location="x1000c1r3j100p0"}[5m2ms]
```

Use the full event `Port` as `location`. The event `Switch` and the telemetry `switch` label use different identifiers. Use only the exact `location` equality matcher and preserve raw samples by omitting filters on sample values, functions, aggregations, subqueries, and time modifiers. The deployment asserts each source's cluster independently.

## Interpretation

Describe overlapping jobs as potentially affected and report the stored samples that support the telemetry finding. The source evidence establishes timing and scope. Root cause, failure, and performance impact require additional evidence. A failed or incomplete required stage does not establish an empty result.
