Defines the Slingshot port-state index family (`pattern_id: slingshot_portstate`)
and the event fields used to search it.

## Quick Facts

- **Parent domain** [OpenSearch logs](overview.md)
- **Pattern ID** `slingshot_portstate`
- **Covers** Port-state events with switch, port, and neighbor identifiers.
- **Time field** `EventTimestamp` records event occurrence. `@timestamp` records ingestion.

## Routing Triggers

Use this reference for timestamped port transitions, including when an edge port
went down or which port-state records match a port, switch, or neighbor.
Controller service messages belong in [controller logs](controller-log.md).
Fabric fault and heartbeat documents belong in [fabric health](fabric-health.md).
Time-series measurements belong in the metric reference for that measurement.

## Field Roles

The paths illustrate registry bindings. Use the field paths confirmed by the live mapping.

| Role | Meaning | Illustrative path |
|---|---|---|
| Event time | When the transition occurred | `EventTimestamp` |
| Ingestion time | When the event was ingested | `@timestamp` |
| Source timestamp | Additional source timestamp for display | `TimeStamp` |
| `entity_switch` | Reporting switch | `Switch` |
| `entity_port` | Full port identifier | `Port` |
| `entity_neighbor` | Connected fabric neighbor | `Neighbor` |
| `port_type` | Port category | `PortType` |
| `port_state` | Stored transition state | `PortState` |

## Document Kinds

Each document describes a port-state transition. For an edge link-down
request, use the exact source values `PortType = edge` and `PortState = LinkDown`.
Use a port's full identifier when the question supplies it.

## Query Intent Patterns

| Intent | Query shape |
|---|---|
| Find edge-link-down events in a window | Request rows and put the UTC window on `EventTimestamp`. Add exact terms for `PortType = edge`, `PortState = LinkDown`, and any requested port, switch, or neighbor. |
| Find an edge-link-down event at instant T | Use inclusive lower and upper `EventTimestamp` bounds equal to T, with the same exact terms. This shape requires shared exact-instant validation. |
| Count matching event documents | Use the same filters with `size: 0` and exact hit counting. Report the number of documents. |

## Severity and Error Definition

`PortState` describes the recorded transition. Apply the requested stored
state directly. Use other evidence to assess the operational consequences.

## Known Data Caveats

Ingestion may occur after the transition. Use the occurrence timestamp for
event selection, and display ingestion time only when relevant.
When selecting an occurrence to feed another lookup, use exact UTC timestamps
from the question or an executed prerequisite. A relative period such as
“yesterday” requires clarification. Ask for the exact UTC instant or UTC start
and end before executing the lookup.

## Safe Projection

Return the registered timestamps and switch, port, neighbor, port category,
and state fields. The live mapping supplies the field paths.

## Query Examples

A request for an edge link-down on full port `x1000c1r3j100p0` at UTC time T
uses the three exact terms above and `EventTimestamp` bounds `gte: T` and
`lte: T`. This is a specification example for the shared workflow.

## Linking to other sources

- `neighbor-to-job-geoname` links `Neighbor` to the [job record](slurm-jobs.md) `geoname`. Strip the trailing `h` and its digits. For example, `x1000c1s0b0n1h0` becomes `x1000c1s0b0n1`.
- `port-to-congestion-location` links the full `Port` to the [congestion metric](../slingshot/congestion.md) `location` label. Copy it exactly. For example, use `location="x1000c1r3j100p0"` for `Port` value `x1000c1r3j100p0`.

## Interpretation

A matching row establishes that the source recorded a transition for that
port at its occurrence time. Use additional evidence to establish causes or
effects on workload performance. When several distinct events match an
investigation that needs one event, ask which event the user means.
