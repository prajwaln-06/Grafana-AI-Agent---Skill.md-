# Slingshot LinkDown correlation

Select this skill for a read-only investigation of a Slingshot edge link going down, including requests for the jobs running on the connected node or congestion on the affected port. Ordinary log listing, metric lookup, and general OpenSearch time-proximity queries use their own routing rows.

## Evidence and dependencies

1. Find one [Slingshot event](opensearch-logs/slingshot-portstate.md) using `EventTimestamp`, `PortType = edge`, `PortState = LinkDown`, and any explicit event selectors. A time window is inclusive. Ask for a narrower event selection when several distinct events match.
2. Resolve the event `Neighbor` using the configured topology fixture and dataset scope at `EventTimestamp`. The fixture supplies the Slurm server and node geoname. A mapping is valid when `valid_from <= EventTimestamp < valid_until`. Require an unambiguous mapping.
3. Query [Slurm job documents](opensearch-logs/slurm-jobs.md) using the resolved server, geoname, and the event instant. The evidence evaluator checks `start_time <= EventTimestamp < end_time`, deduplicates by `(server_name, job_id)`, and keeps the supporting documents.
4. Retrieve stored samples for the selected event's full `Port` and evaluate `EventTimestamp - 5m <= sample_timestamp <= EventTimestamp` locally. The exercise marks a sample elevated at `value > 75`. Keep series separate and report missing samples as unknown congestion.

## Metric query generation

The correlation metric catalog supplies `congestion_rxcongestion_cassini_blockedpercentage` and its label metadata. Generate one bare PromQL range-vector selector for an instant query. Use the supplied `metric`, `label`, `location`, and `selector_window`. Escape backslashes and double quotes in the label value. Copy the selector window exactly. The executor binds the event-derived instant and the evaluator applies the exact sample window and threshold.

For example, a selected event on port `x1000c1r3j100p0` yields:

```promql
congestion_rxcongestion_cassini_blockedpercentage{location="x1000c1r3j100p0"}[5m2ms]
```

Use the full event `Port` as `location`. The event `Switch` and the telemetry `switch` label use different identifiers. Use only the exact `location` equality matcher and preserve raw samples by omitting filters on sample values, functions, aggregations, subqueries, and time modifiers. The deployment asserts each source's cluster independently.

## Interpretation

Describe overlapping jobs as potentially affected and report the stored samples that support the telemetry finding. The source evidence establishes timing and scope. Root cause, failure, and performance impact require additional evidence. A failed or incomplete required stage does not establish an empty result.
