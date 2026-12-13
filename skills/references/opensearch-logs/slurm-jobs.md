Defines the Slurm job index family (`pattern_id: slurm_jobs`) and the
semantics of its job and node-location records.

## Quick Facts

- **Parent domain** [OpenSearch logs](overview.md)
- **Pattern ID** `slurm_jobs`
- **Covers** Job execution intervals, assigned nodes, and recorded outcomes.
- **Time fields** `start_time` and `end_time` describe the execution interval. `@timestamp` is ingestion metadata.

## Routing Triggers

Use this reference for jobs that started in a time window, jobs active on
a node at an explicit UTC instant, or recorded job outcomes. Port transitions
belong in [port-state events](slingshot-portstate.md). System messages by
service belong in [controller logs](controller-log.md).

## Field Roles

The paths illustrate registry bindings. Use the field paths confirmed by the live mapping.

| Role | Meaning | Illustrative path |
|---|---|---|
| `entity_server` | Workload manager owning the job | `server_name` |
| `entity_job` | Job identifier on that workload manager | `job_id` |
| Job name | Workload display name | `job_name` |
| `entity_node_location` | Location of the node represented by this document | `geoname` |
| Assigned nodes | Full node assignment repeated on each location document | `nodes_assigned` |
| Execution start | When the job started | `start_time` |
| Execution end | When the job ended | `end_time` |
| `job_state` | Recorded job state | `job_state` |
| Exit code | Recorded completion code | `exit_code` |

## Document Kinds

A job can have one document per node location. Each document repeats the full
assignment in `nodes_assigned`. The pair `(server_name, job_id)` identifies one
job. A job identifier can appear on more than one server.

## Query Intent Patterns

| Intent | Query shape |
|---|---|
| Find jobs that started in a window | Request rows with a bounded `start_time` interval and the requested server or node-location filters. |
| Find jobs running on a node at instant T | Filter on the node location and any requested server. Apply `start_time <= T` and `end_time > T` at the same exact UTC instant. Ask for that instant when the question and upstream evidence do not supply it. |
| Inspect a job's recorded outcome | Filter the job and server within the requested start window. Return its recorded state and exit code. |

## Severity and Error Definition

Report the job state and exit code supplied by the source. Assess job failure
using job evidence such as an explicit failure state. An overlapping network
event alone supports only potential impact.

## Known Data Caveats

One job may have several matching location documents. Row results group
duplicates by the job identity pair. OpenSearch hit totals count documents.
For a job active at T, the required interval is `start_time <= T < end_time`.
A missing or null `end_time` leaves the interval incomplete, so the query
excludes that document. A job without an end record may still be running.
The search covers `slurm_jobs-*`, including earlier indices that can hold an
overlapping job. The registry has no verified maximum job duration.

## Safe Projection

Return the registered job identifiers, interval, assigned nodes, location,
state, and exit code. Use the exact field bindings from the live mapping.

## Query Examples

For jobs active on a supplied node location at instant T, query the location
with an exact term and use `lte: T` on `start_time` and `gt: T` on
`end_time`. This is a specification example for the shared workflow.

## Linking from other sources

`neighbor-to-job-geoname` links the selected [port-state event](slingshot-portstate.md) `Neighbor` to the job record's `geoname`. Strip only the trailing `h` and its digits. For example, `x1000c1s0b0n1h0` becomes `x1000c1s0b0n1`. Use the event occurrence timestamp to evaluate the job interval.

## Interpretation

A matching job was running on the matched node at that instant and was
potentially affected by the event. Job failure or slowdown requires additional
evidence. The source records job state and exit code independently of the
event.
