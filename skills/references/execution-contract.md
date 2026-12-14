Defines the output shape attached to a query after it has been validated and run —
this is a downstream stage, never part of query construction itself.

## Scope

An `execution` block is attached only to results whose `status` is `ok` or
`panic_mode_best_effort` (see [SKILL.md §9](../SKILL.md)). No other status ever
receives one. If validation (SKILL.md §6 Step 7) fails, this stage does not run the
query at all.

For one question that could refer to several source scopes, `ambiguous_metric`
lists at least two relevant candidates and asks the user to choose. If the scope
must be clarified first to identify relevant candidates, use `declined` with
reason `parameter_requires_clarification` and a scope question. Both replies
carry a clarification and omit the query and execution block.

## The `execution` block

```json
{
  "execution_status": "success",
  "resolved_time_range": {"start": "2026-08-01T10:15:00Z", "end": "2026-08-01T10:30:00Z", "step_seconds": 60},
  "series": [
    {"labels": {"instance": "node-1:9100"}, "points": [{"timestamp": "2026-08-01T10:15:00Z", "value": 34.2}]}
  ],
  "series_count": 1,
  "endpoint": "http://localhost:9090",
  "fetched_at": "2026-08-01T10:30:02Z"
}
```

`execution_status` is a closed enum:

* **`success`** — Query executed, at least one series returned.
* **`empty_result`** — Query executed validly, zero series returned.
* **`endpoint_unreachable`** — Could not connect to the backend at all.
* **`endpoint_error`** — Backend reachable but rejected the query, or returned a
  non-2xx/non-JSON response.
* **`timeout`** — Request exceeded the configured timeout.
* **`not_executed`** — The lookup did not run. In a multi-step response, `declined`
  with reason `dependency_not_satisfied` identifies a lookup skipped because a
  prerequisite supplied no usable result. Its `executed` flag is false and it
  has no execution block.

Any status other than `success` includes an `error` string; `series` is `[]` and
`series_count` is `0`.

## The `series` shape (backend-agnostic)

A list of `{labels, points}` objects, identical in shape regardless of backend.
`labels` are the returned dimension key/value pairs. `points` is
`{timestamp (ISO-8601 UTC), value (number)}`.

## Relationship to the construction-time `time_range`

Prometheus `time_range.from` and `.to` can be relative (`"now-1h"`, `"now"`),
fixed UTC instants, or fixed UTC instants with a signed offset. The executor
resolves them to UTC and reports the instants sent to the backend in
`resolved_time_range`. Fixed expressions in those contract fields are ineligible
for the Prometheus query-plan cache.

For a `query_type: "instant"` result (SKILL.md §8 "Instant vs. range"), the
construction-time `time_range` is `{"time": "<time expression>"}` instead
of `{"from", "to", "step"}`, and `resolved_time_range` is correspondingly
`{"instant": "<resolved ISO-8601 UTC timestamp>"}` instead of the
`{"start", "end", "step_seconds"}` shape shown above. `series[].points` for an
instant result normally holds exactly one point per series (the value at that
instant), not a series of points across a window.

## Time expression grammar

See [prometheus-fundamentals.md](prometheus-fundamentals.md) for the Prometheus
time-expression grammar and resolution rules this stage must honor. The executor
uses the OpenSearch DSL date bounds described in
[opensearch-fundamentals.md](opensearch-fundamentals.md) and sends anchored
offsets as resolved UTC instants. For a registered active-at query,
`resolved_time_range` reports the evaluated instant with `mode: "active_at"`,
and `metadata.index_searched` reports the actual index target.

## Multi-step reads

Each routed lookup appears in `results` with `intent_id`, `ask`,
`reference_used`, `data_source`, `depends_on`, and its generated `query`.
`executed` is true when the backend returned a successful or empty result.
Check `execution_status` for errors and for lookups that did not run. Rows,
series, and buckets keep the ordinary shape under `execution`. The
`interpretation` field contains the matched reference's Interpretation text
when it has one. A clarification includes its candidate evidence when available.
The backend assigns `intent_1`, `intent_2`, and so on in the Router's plan order
and rewrites `depends_on` to use those IDs.
