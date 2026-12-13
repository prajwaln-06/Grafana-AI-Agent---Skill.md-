# Event correlation demo against the running simulator

The demo uses the simulator controller on `8000`, OpenSearch on `9250`, Prometheus on `9090`, and live Gemini. A scenario is one batch of test data added to those running services. The controller schedules it, the log generator indexes its events and jobs, and Prometheus stores the congestion readings it scrapes. [One-question-at-a-time instructions](MANUAL_QUERY_CHECKS.md)

## Check the simulator

Check the running services first.

~~~powershell
Invoke-RestMethod http://127.0.0.1:8000/correlation/topology
Invoke-RestMethod http://127.0.0.1:9250/_cluster/health
Invoke-RestMethod http://127.0.0.1:9090/-/ready
(Invoke-RestMethod http://127.0.0.1:9090/api/v1/targets).data.activeTargets |
    Where-Object { $_.labels.job -eq 'simulated_link_correlation' } |
    Select-Object scrapeUrl, health, lastError
~~~

If the topology endpoint lists the Slurm mappings and the scrape target shows `up`, proceed with testing. The port-state and jobs indices are populated when the first scenario writes its evidence.

If the existing containers are stopped, start them from the simulator checkout and repeat the health checks.

~~~powershell
Set-Location 'D:\prom-simulator\prom-simulator'
docker compose -f docker-compose.yml -f docker-compose.opensearch.yml start
~~~

Use the following block when installing the correlation support into an already-running stack for the first time. The simulator checkout is at `D:\prom-simulator\prom-simulator` on branch `feat/simulator-correlation`.

~~~powershell
Set-Location 'D:\prom-simulator\prom-simulator'
docker compose -f docker-compose.yml -f docker-compose.opensearch.yml up -d --build --no-deps sim-controller log-generator
docker exec prom-simulator-prometheus-1 promtool check config /etc/prometheus/prometheus.yml
docker kill --signal HUP prom-simulator-prometheus-1
~~~

## Run all seven questions automatically

In the agent checkout, use the project's Python environment and configure `GEMINI_API_KEY` in the environment or your `.env`. If the key is in another checkout, pass its path with `--env-file`. If the simulator controller requires an API key, set `SIM_API_KEY` in the shell.

~~~powershell
python .\scripts\demo_event_correlation.py
~~~

The script starts a scenario unless you supply `--run-id`. It waits for the scheduled events, completed Slurm jobs, and stored Prometheus samples, then runs the questions through the regular agent API. The questions use the actual event times, ingestion time, and port identifiers from this simulator run. Use `--sim-url`, `--opensearch-url`, and `--prometheus-url` if your simulator uses different ports.

| Case | Question | Expected evidence |
| --- | --- | --- |
| Q1 | Which Slurm jobs were running when the selected edge link went down, and was its port congested? | `completed`. The event's topology points to the expected Slurm node, the overlapping job is returned, and stored same-port samples of `100` are elevated. |
| Q2 | Investigate the same port within the run's UTC search window. Which jobs were active? | `completed`. The search uses both window bounds. The overlapping job is returned and the job ending exactly at the event is excluded. |
| Q3 | Investigate the threshold port at its event time. Was the port congested? | `completed`. OpenSearch finds the event. Prometheus returns stored samples of exactly `75` with an empty elevated series. |
| Q4 | Investigate the LinkDown at the shared event time. | `needs_clarification`. Both candidate ports are shown and the workflow stops after the event search. |
| Q5 | Investigate the positive port at its actual ingestion time. | `no_event`. The search uses `EventTimestamp`. |
| Q6 | Investigate a nonexistent port at the shared event time. | `no_event`. Only the event search executes. |
| Q7 | Which Slurm jobs were active when the Slingshot edge link went down yesterday? | `needs_input` with `time_required`. The request has no source queries. |

The report is written to `testlogs/correlation_scenario_results.json`. Read `passed_count` for the number of cases whose assertions passed, `http_ok_count` for HTTP 200 responses, and `workflow_completed_count` for fully completed correlations. A clean seven-case run has counts of **7**, **7**, and **3**, respectively. `source_checks` records the samples read directly from Prometheus and the boundary jobs read from OpenSearch.

To replay Q3 using the same indexed events and stored samples, substitute a run ID still known to the controller.

~~~powershell
python .\scripts\demo_event_correlation.py --run-id RUN_ID --case Q3 --report testlogs/correlation_q3_results.json
~~~

Inspect `routing.plan` for the selected sources and `event_correlation.failure` if a stage stops. Q3 passes when the metric query executes and the response shows samples in the window with an empty elevated series.

For manual testing, follow the checklist to prepare the scenario, start `run_server.py`, and send each question yourself. [Manual query checklist](MANUAL_QUERY_CHECKS.md) · [Correlation field and time rules](EVENT_CORRELATION.md)
