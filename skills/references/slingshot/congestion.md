Defines the port congestion measurement used for Slingshot telemetry.

## Quick Facts

- **Parent exporter** [Slingshot](overview.md)
- **Domain** Congestion
- **Covers** Stored congestion values for one full port identifier.
- **Metric count** 1
- **Source** Simulator telemetry and the project exercise. Production vendor metadata is pending.

## Domain Fundamentals

### Common Labels & Dimensions

Series are scoped to a fabric port. The simulator exposes `location`, `switch`, and `port`; confirm available label keys from live discovery. `location` contains the full port identifier, such as `x1000c1r3j100p0`, and matches the `Port` of a port-state event. The telemetry `switch` label and event `Switch` use different formats. Use the full-port match for that association.

### Confusable Measurements

> No confusable measurements are currently defined for this domain.

## Metric Definitions

### `congestion_rxcongestion_cassini_blockedpercentage`

- **Category:** Fabric congestion
- **Purpose:** Retrieve stored Cassini receive-congestion blocked readings by full port. Simulator metadata reports a gauge. The provisional percent interpretation on a 0–100 scale is based on simulator readings of 50, 75, 80, and 100. Prometheus leaves the unit blank, and the vendor unit is unverified.
- **Type:** `Gauge`
- **Unit:** Provisional percent on a 0–100 scale for the simulator exercise. Prometheus reports a blank unit. Vendor confirmation is pending.
- **Use when:** The question asks for congestion on a known Slingshot port or elevated readings around an event time.
- **Do not use / confusable with:** Use the OpenSearch port-state reference to establish when a transition occurred.
- **Relevant scope:** One full fabric port and the source series returned for it.
- **Additional known labels:** The series can carry a switch and a port component as well as their full port identity. Confirm each label key from the running datasource.
- **Intent examples:** “Was this port congested around time T?” and “Show elevated congestion readings for this full port ID.”
- **Metric-specific query/result semantics:** Read the gauge directly. For an event at T, use the inclusive interval from T minus five minutes through T. Apply `> 75` to raw values for the simulator exercise, and identify it as a project rule in the answer. That comparison uses the recorded numbers independently of a vendor unit. Keep every returned series and its labels. Avoid aggregations, derivatives, and unit conversion. Return `unsupported_metric` for an interpretation or calculation that requires a verified deployed unit.
- **Query examples:** Use the following shape with a runtime-confirmed `location` label and full event port. The approved shape is specified here for the acceptance run. The simulator's type and stored values were checked independently.

  ```promql
  congestion_rxcongestion_cassini_blockedpercentage{location="<Port>"} > 75
  ```

## Domain-Specific Guardrails

For event-timed congestion questions, an instant in the wording anchors the
five-minute range even if the question says “at T”. Use `query_type: "range"`
with `time_range.from` equal to `T-5m` and `time_range.to` equal to `T`. This
metric-specific rule takes precedence over the ordinary choice of an instant
query for a question phrased as a single time. For example, an event at
`2026-12-13T13:00:34Z` uses:

```json
{
  "query_type": "range",
  "time_range": {"from": "2026-12-13T13:00:34Z-5m", "to": "2026-12-13T13:00:34Z", "step": "15s"}
}
```

A threshold comparison retains the samples above 75 and preserves their values
and series identities. Treat the inferred percent scale as provisional when
presenting values.
For an event-timed investigation where the occurrence time is left blank or
cannot be established, return `declined` with reason
`parameter_requires_clarification` and ask for the exact UTC time or interval.
Ask for the missing scope if the full port or its label cannot be established.
An unfiltered or current query cannot answer a port-specific historical question.

## Linking from other sources

`port-to-congestion-location` links the selected [port-state event](../opensearch-logs/slingshot-portstate.md) `Port` to the Prometheus `location` label. Copy the full identifier unchanged. For example, `Port` value `x1000c1r3j100p0` becomes `location="x1000c1r3j100p0"`. Base the time window on the occurrence timestamp.

## Interpretation

An empty result means the query returned no sample above 75. Data availability remains unknown without a separate coverage check. The threshold of 75 is a project rule for this exercise. An elevated sample supports a congestion finding for the selected port and interval. Establishing the cause or job impact requires additional evidence.
