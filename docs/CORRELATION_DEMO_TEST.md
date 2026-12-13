# Event correlation on the running simulator

Use the existing OpenSearch and Prometheus data. Start the normal backend with
`DEPENDENT_QUERY_RESOLUTION_ENABLED=true` and load `Ask-Check` from the
[manual query checklist](MANUAL_QUERY_CHECKS.md). The example below was verified
with real Gemini, OpenSearch on `9250`, and Prometheus on `9090`.

## Q1. Exact event, overlapping jobs, and congestion

```powershell
Ask-Check 'COR-01' 'When the Slingshot edge link on port x1000c4r1j24p1 went down at 2026-12-13T13:00:34Z, which Slurm jobs were running and was its port congested?'
```

Expect three intents. The event query uses the supplied `Port`, `PortType=edge`,
`PortState=LinkDown`, and equal inclusive `EventTimestamp` bounds. The job query
uses the event's linked location and `start_time <= T < end_time`. The Prometheus
query uses `location="x1000c4r1j24p1"` and `> 75` over `12:55:34Z` to `13:00:34Z`.
Inspect `executed`, `execution_status`, and the actual rows and points below
`execution`. If the simulator expired this data, use a retained event's port and
occurrence time to run the same check.

## Q2. Exact port within a time range

```powershell
Ask-Check 'COR-02' 'Between 2026-12-13T12:58:34Z and 2026-12-13T13:02:34Z, find the edge link-down event on port x1000c4r1j24p1 and the jobs running when it happened.'
```

Expect an inclusive occurrence-time search and a job lookup anchored to the
returned event, provided it is the only candidate. A job ending exactly at the
event time is excluded by the strict end bound.

## Q3. Sample equal to the exercise threshold

Use a retained event whose port has readings of exactly `75` and no higher
readings in the five minutes ending at the event. Confirm the sample directly
in Prometheus with the same location selector and time range, omitting the
threshold comparison for that coverage check.

```powershell
$thresholdPort = Read-Host 'Full port identifier for the retained threshold event'
$thresholdAt = Read-Host 'UTC occurrence time of that event'
Ask-Check 'COR-03' "When the Slingshot edge link on port $thresholdPort went down at $thresholdAt, which Slurm jobs were running and was its port congested?"
```

The Prometheus query should execute with `> 75` and return an empty result.
The filtered result alone leaves data availability unknown.

## Q4. Multiple events at one time

```powershell
$sharedAt = Read-Host 'A UTC occurrence time shared by several retained edge LinkDown events'
Ask-Check 'COR-04' "When the Slingshot edge link went down at $sharedAt, which Slurm jobs were running on its connected node?"
```

Expect a clarification asking which event to use, with up to five candidates.
The dependent job query has `executed: false`.

## Q5. Ingestion time and occurrence time differ

```powershell
Ask-Check 'COR-05' 'When the edge link on port x1000c4r1j24p1 went down at 2026-12-13T13:00:37.608Z, which Slurm jobs were running on its connected node?'
```

`13:00:37.608Z` is the recorded ingestion time of the Q1 event. Its occurrence
time is `13:00:34Z`. The event search uses `EventTimestamp` and returns no event
for that ingestion instant unless a separate event actually occurred then.

## Q6. Nonexistent port

```powershell
Ask-Check 'COR-06' 'When the Slingshot edge link on nonexistent port x9999c9r9j999p9 went down at 2026-12-13T13:00:34Z, which Slurm jobs were running on the connected node?'
```

Expect an executed empty event search and a skipped job lookup. The query should
retain the full supplied port value.

## Q7. Missing exact UTC time

```powershell
Ask-Check 'COR-07' 'Which Slurm jobs were running when the Slingshot edge link went down yesterday?'
```

Expect a request for an explicit UTC time or interval before any source query executes.

To inspect any saved answer without sending another request:

```powershell
Show-Check Route
Show-Check Queries
Show-Check Results | Out-Host -Paging
```

[Source and interpretation rules](EVENT_CORRELATION.md)
