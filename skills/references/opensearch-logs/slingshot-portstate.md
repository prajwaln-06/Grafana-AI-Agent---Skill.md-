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

This family is queried only by the event-correlation workflow, which builds its
queries deterministically in Python. It is deliberately **not** listed in the
SKILL.md routing table, so generic log questions are never routed here.

The records carry no cluster field. Cluster scope is supplied as dataset
metadata by the workflow, never inferred from or added to these documents.
