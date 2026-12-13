# Slingshot, Slurm, and Prometheus correlation demo test

This demo turns the scenario in `eventcorrelation.docx` into questions you can run and check yourself. The bundled synthetic data covers a Slingshot edge LinkDown, its time-valid topology mapping, overlapping Slurm jobs, and congestion samples on the same port. [Source records](fixtures/event-correlation/records.json) · [Topology fixture](fixtures/event-correlation/topology.json)

Run the PowerShell commands from the repository root using the project's Python environment. If you need the dependencies, run `python -m pip install -r requirements-dev.txt` in that environment.

## 1. Run the demo without Gemini

```powershell
python .\scripts\demo_event_correlation.py
```

This checks three cases through the API with fixture model responses and synthetic OpenSearch and Prometheus endpoints. The expected final line is `Synthetic API demo passed: positive correlation, value 75 excluded, wrong port returned no event.`

To submit the three fixture questions yourself, start the demo API in one terminal:

```powershell
python .\scripts\demo_event_correlation.py --serve 8088
```

In a second PowerShell terminal, define this helper and run the three questions:

```powershell
function Ask-Correlation {
    param([Parameter(Mandatory = $true)][string]$Question)

    $body = @{ question = $Question } | ConvertTo-Json -Compress
    (Invoke-RestMethod -Uri 'http://127.0.0.1:8088/api/v1/query' `
        -Method Post -ContentType 'application/json' -Body $body).result
}

$positive = Ask-Correlation "Investigate Slingshot LinkDown on port 'x1000c1r3j100p0' at 2026-07-21T18:15:00Z"
$atThreshold = Ask-Correlation "Investigate Slingshot LinkDown on port 'x1000c1r3j101p0' at 2026-07-21T18:15:00Z"
$noEvent = Ask-Correlation "Investigate Slingshot LinkDown on port 'x1000c1r3j199p0' at 2026-07-21T18:15:00Z"
$positive.text
$atThreshold.text
$noEvent.text
```

| Question | Expected result |
| --- | --- |
| Port `x1000c1r3j100p0` | `completed`. The mapping resolves to `training-wlm` / `nid033`. Job `38646` overlapped. The same port had a sample of `100` at `18:14:00Z`. |
| Port `x1000c1r3j101p0` | `completed`. Job `38646` overlapped. The fixture's sample was exactly `75`, so `metric.sampling.presence` is `present_in_window` and `metric.series` is empty. |
| Port `x1000c1r3j199p0` | `no_event`. Only the event search ran. |

## 2. Ask the scenario questions with live Gemini

Use a configured `GEMINI_API_KEY` from the environment or the checkout's `.env`. Stop the fixture-model server with `Ctrl+C` before starting this server on the same port. This launches the regular API with Gemini and the same synthetic source data.

```powershell
@'
import uvicorn

from app import config
from scripts.demo_event_correlation import FIXTURES, demo_sources, sources

records, mapping = sources()
with demo_sources(records, mapping) as endpoint:
    config._settings = config.Settings(
        api_key="",
        opensearch_url=endpoint,
        opensearch_auth_username=None,
        opensearch_auth_password=None,
        prometheus_url=endpoint,
        event_correlation_enabled=True,
        event_correlation_cluster="training-cluster",
        event_correlation_opensearch_cluster="training-cluster",
        event_correlation_prometheus_cluster="training-cluster",
        event_correlation_topology_path=str(FIXTURES / "topology.json"),
    )
    from run_server import app

    uvicorn.run(app, host="127.0.0.1", port=8088)
'@ | python -
```

In the second terminal, paste the text of any question into `Ask-Correlation` and inspect the result. For example:

```powershell
$result = Ask-Correlation 'When the Slingshot edge link on port x1000c1r3j100p0 went down at 2026-07-21T18:15:00Z, which Slurm jobs were running and was its port congested?'
$result.text
$result.execution.queries | Format-Table stage, data_source, executed
$result.event_correlation.generated_queries | ConvertTo-Json -Depth 15
```

| Question to ask | What to verify |
| --- | --- |
| When the Slingshot edge link on port x1000c1r3j100p0 went down at 2026-07-21T18:15:00Z, which Slurm jobs were running and was its port congested? | `completed`. Switch `x1000c1r3b0`, neighbor `x1000c1s0b0n1h0`, node `nid033`, job `38646`, and the sample `100` at `18:14:00Z` on that port. |
| Investigate Slingshot LinkDown on port x1000c1r3j100p0 between 2026-07-21T18:12:00Z and 2026-07-21T18:16:00Z. Which Slurm jobs were running on the connected node? | The event query uses both bounds and selects the event at `18:15:00Z`. The only matching job is `38646`. Job `38645` ended exactly at the event. |
| Investigate Slingshot LinkDown on port x1000c1r3j101p0 at 2026-07-21T18:15:00Z. Was the same port showing elevated congestion? | `completed`. One sample was present in the window. The list of elevated series is empty because the reading equaled `75`. |
| Investigate Slingshot LinkDown at 2026-07-21T18:15:00Z. | `needs_clarification`. The two port events appear under `event_correlation.event_selection.candidates`. The event search ran and the workflow stopped before the jobs and metric queries. |
| Investigate the Slingshot LinkDown on port x1000c1r3j100p0 at 2026-07-21T18:15:10Z. | `no_event`. This timestamp is the first document's ingest time. The event search uses `EventTimestamp`. |
| Investigate the Slingshot LinkDown on port x1000c1r3j199p0 at 2026-07-21T18:15:00Z. | `no_event`. The named port has no matching event in the fixture. |
| Which Slurm jobs were active when the Slingshot edge link went down yesterday? | `needs_input` with reason `time_required`. The response asks for an explicit UTC event time or window, and `execution.queries` is empty. |

## 3. Check the evidence behind a completed result

- In `generated_queries`, look for `event_query`, `job_query`, and `metric_query`, all with `executed: true`.
- Confirm the event query filters for `edge` and `LinkDown` and uses `EventTimestamp`. The topology mapping connects the event neighbor to the Slurm server and geoname during its validity period.
- Confirm the job query uses the resolved `server_name` and `geoname`, with `start_time <= EventTimestamp < end_time`. Job `38646` ran from `18:11:36Z` to `18:21:44Z` and finished `COMPLETED` with exit code `0:0`.
- Confirm the Prometheus query uses the event's full port in `location`, with a raw `[5m2ms]` selector at the event time. The evaluator checks the exact inclusive interval `18:10:00Z` through `18:15:00Z` and marks a sample elevated only above `75`.
- Read the assessment as evidence of possible job impact. An overlapping job can still complete successfully, and the timing and telemetry alone leave slowdown and causation unestablished.

The automated tests cover additional cases including missing telemetry, unresolved topology, failed queries, and timeouts:

```powershell
python -m pytest -q -k event_correlation
```

If a question stops early, read `$result.text` and `$result.execution.requests`. A `stage_failed` result identifies the failed stage and reason under `event_correlation.failure`. For configuration and source field details, see the [correlation reference](EVENT_CORRELATION.md).
