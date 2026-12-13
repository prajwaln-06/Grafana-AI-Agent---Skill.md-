Defines the Slingshot port-state index (`pattern_id: slingshot_portstate`) used by
the dedicated `event_correlation` workflow (`app/event_correlation/`).

## Quick Facts

- **Parent domain:** opensearch-logs ([overview.md](overview.md))
- **`pattern_id`:** `slingshot_portstate` (index `slingshot_portstate`, resolved by the registry)
- **Event time:** `EventTimestamp` (registered as the time field). `@timestamp` is
  ingest time and is never used as the event time here.
- **Fields:** `Switch`, `Port`, `PortType`, `Neighbor`, `PortState`,
  `EventTimestamp`, `TimeStamp` (display only), `@timestamp` (display only)
- **Selected events:** `PortType` = `edge` and `PortState` = `LinkDown`

## Scope

This family is registered for LinkDown investigations through the
[correlation skill](../event-correlation.md). Use the resolved field paths from
mapping discovery and the exact literals supplied for this stage.

## Event query generation

Return an OpenSearch body with `track_total_hits: true`, the supplied `size`,
`_source` set to the supplied `projection` in order, and
`"sort": [{"<resolved EventTimestamp path>": {"order": "asc"}}]`. Use
`"query": {"bool": {"filter": [...]}}`. Add one `term` clause for each
supplied `required_values` entry using its resolved `exact_match` path.
Add one `range` on the resolved `EventTimestamp` path with `gte: window_start`
and `lte: window_end`, including when both bounds are equal. Use these clauses
as the complete filter. The workflow checks matching documents, including
event identity and timestamp, before it selects an event.

The records carry no cluster field. Cluster scope is supplied as dataset
metadata by the workflow, never inferred from or added to these documents.
