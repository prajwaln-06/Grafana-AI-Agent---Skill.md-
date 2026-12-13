"""Run the correlation demo against the simulator's OpenSearch and Prometheus."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import requests
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import config  # noqa: E402
from app.event_correlation.metric_query import build_promql  # noqa: E402
from app.event_correlation.rules import ELEVATED_THRESHOLD  # noqa: E402
from app.event_correlation.timeutil import parse_utc  # noqa: E402


@dataclass(frozen=True)
class Case:
    question: str
    status: str
    stages: tuple[str, ...]


ALL_STAGES = ("event_query", "job_query", "metric_query")
EVENT_ONLY = ("event_query",)


def get_json(url, **kwargs):
    response = requests.get(url, timeout=5, **kwargs)
    response.raise_for_status()
    return response.json()


def simulator_run(url, run_id):
    if run_id:
        return get_json(f"{url}/correlation/runs/{run_id}")
    token = os.environ.get("SIM_API_KEY")
    response = requests.post(f"{url}/correlation/runs", headers={"X-API-Key": token} if token else {}, timeout=10)
    if not response.ok:
        raise RuntimeError(f"The simulator could not start a correlation run (HTTP {response.status_code}). "
                           f"{response.text[:250]}")
    return response.json()


def stored_samples(settings, case):
    data = get_json(f"{settings.prometheus_url.rstrip('/')}/api/v1/query", params={
        "query": build_promql(case["port"]), "time": parse_utc(case["event_time"]).timestamp(),
    })["data"]
    return [float(value) for series in data["result"] for _, value in series["values"]]


def search(settings, index, query):
    response = requests.post(f"{settings.opensearch_url.rstrip('/')}/{index}/_search",
                             json={"query": query, "size": 20, "track_total_hits": True},
                             auth=settings.opensearch_auth, timeout=5)
    if response.status_code == 404:
        return []
    response.raise_for_status()
    data = response.json()
    hits = data["hits"]
    if (data.get("timed_out") or data["_shards"]["failed"] or hits["total"]["relation"] != "eq"
            or hits["total"]["value"] > 20):
        raise RuntimeError(f"The independent source check for {index} did not return a complete result.")
    return [hit["_source"] for hit in hits["hits"]]


def wait_for_evidence(sim_url, run, settings):
    print(f"Simulator run {run['id']}. Waiting for indexed events, completed jobs, and Prometheus scrapes.", flush=True)
    deadline = monotonic() + 90
    while monotonic() < deadline:
        state = get_json(f"{sim_url}/correlation/runs/{run['id']}")["state"]
        if state != "published":
            sleep(2)
            continue

        cases = run["cases"]
        if cases["threshold"]["source_value"] != ELEVATED_THRESHOLD:
            raise RuntimeError(f"Q3 requires the simulator threshold port to publish exactly {ELEVATED_THRESHOLD}.")
        events = search(settings, "slingshot_portstate", {"bool": {"should": [
            {"bool": {"filter": [{"term": {"Port": item["port"]}},
                                 {"term": {"PortState": "LinkDown"}},
                                 {"range": {"EventTimestamp": {
                                     "gte": item["event_time"], "lte": item["event_time"]}}}]}}
            for item in cases.values()
        ], "minimum_should_match": 1}})
        expected_jobs = {item[key] for item in cases.values() for key in ("job_id", "boundary_job_id")}
        jobs = search(settings, "slurm_jobs-*", {"terms": {"job_id": sorted(expected_jobs)}})
        if len(events) < len(cases) or {job["job_id"] for job in jobs} != expected_jobs:
            sleep(2)
            continue
        expected_events = {(case["port"], parse_utc(case["event_time"])) for case in cases.values()}
        actual_events = {(event["Port"], parse_utc(event["EventTimestamp"])) for event in events}
        if len(events) != len(cases) or actual_events != expected_events:
            raise RuntimeError("The simulator run returned duplicate or unexpected event records.")
        samples, boundary_jobs = {}, {}
        jobs_by_id = {job["job_id"]: job for job in jobs}
        for name, case in cases.items():
            values = stored_samples(settings, case)
            if not values or any(value != case["source_value"] for value in values):
                raise RuntimeError(f"Prometheus returned {values} for {name}; expected stored samples of "
                                   f"{case['source_value']}. Check the simulator scrape target.")
            boundary_job = jobs_by_id[case["boundary_job_id"]]
            if parse_utc(boundary_job["end_time"]) != parse_utc(case["event_time"]):
                raise RuntimeError(f"The simulator's boundary job for {name} did not end at the event time.")
            samples[name], boundary_jobs[name] = values, boundary_job
        primary = next(event for event in events if event["Port"] == cases["positive"]["port"])
        if parse_utc(primary["@timestamp"]) <= parse_utc(primary["EventTimestamp"]):
            raise RuntimeError("The simulator did not expose a distinct ingestion time for Q5.")
        return {"ingestion_time": primary["@timestamp"], "stored_sample_values": samples,
                "boundary_jobs": boundary_jobs}
    raise RuntimeError("OpenSearch did not return the complete events and jobs for this simulator run within 90 seconds.")


def questions(run, ingestion_time):
    at = run["event_time"]
    port = run["cases"]["positive"]["port"]
    threshold_port = run["cases"]["threshold"]["port"]
    return {
        "Q1": Case(f"When the Slingshot edge link on port {port} went down at {at}, "
                   "which Slurm jobs were running and was its port congested?", "completed", ALL_STAGES),
        "Q2": Case(f"Investigate Slingshot LinkDown on port {port} between {run['window_start']} and "
                   f"{run['window_end']}. Which Slurm jobs were running on the connected node?",
                   "completed", ("event_query", "job_query")),
        "Q3": Case(f"Investigate Slingshot LinkDown on port {threshold_port} at {at}. "
                   "Was the same port showing elevated congestion?", "completed", ("event_query", "metric_query")),
        "Q4": Case(f"Investigate Slingshot LinkDown at {at}.", "needs_clarification", EVENT_ONLY),
        "Q5": Case(f"Investigate the Slingshot LinkDown on port {port} at {ingestion_time}.", "no_event", EVENT_ONLY),
        "Q6": Case(f"Investigate the Slingshot LinkDown on port {port}-missing at {at}.", "no_event", EVENT_ONLY),
        "Q7": Case("Which Slurm jobs were active when the Slingshot edge link went down yesterday?", "needs_input", ()),
    }


def problems(name, case, run, status_code, payload):
    result = payload.get("result") or {}
    evidence = result.get("event_correlation") or {}
    execution = result.get("execution") or {}
    stages = tuple(query["stage"] for query in execution.get("queries", []) if query.get("executed"))
    issues = []
    if status_code != 200:
        issues.append(f"Expected HTTP 200, received {status_code}.")
    if result.get("status") != case.status or stages != case.stages:
        issues.append(f"Expected {case.status} with {case.stages}, received {result.get('status')} with {stages}.")
        return issues
    if name in {"Q1", "Q2", "Q3"}:
        port = run["cases"]["threshold" if name == "Q3" else "positive"]
        event = evidence["event"]
        if (event["Port"], event["EventTimestamp"]) != (port["port"], port["event_time"]):
            issues.append("The selected event differs from the simulator run.")
        if "job_query" in stages:
            mapping = evidence["topology"]["mapping"]
            if (mapping["slurm_node"], mapping["slurm_server"]) != (port["slurm_node"], port["slurm_server"]):
                issues.append("The resolved topology differs from the simulator run.")
            if [job["identity"]["job_id"] for job in evidence["jobs"]] != [port["job_id"]]:
                issues.append("Expected only the overlapping job. The job ending at the event is outside the interval.")
        if "metric_query" in stages:
            metric = evidence["metric"]
            execution = next(item for item in evidence["executions"] if item["stage"] == "metric_query")
            observed = [point["value"] for series in execution["series"] for point in series["points"]]
            values = [sample["value"] for series in metric["series"] for sample in series["samples"]]
            expected_values = {port["source_value"]}
            expected_elevated = expected_values if name == "Q1" else set()
            if set(observed) != expected_values or set(values) != expected_elevated:
                issues.append("The stored samples or the elevated values differ from the simulator run.")
    if name == "Q2":
        event_search = evidence["generated_queries"][0]["query"]
        bounds = {"gte": run["window_start"], "lte": run["window_end"]}
        if not any(bounds in term.get("range", {}).values() for term in event_search["query"]["bool"]["filter"]):
            issues.append("The event search did not use both requested window bounds.")
    if name == "Q4":
        ports = {event["Port"] for event in evidence["event_selection"]["candidates"]}
        if ports != {run["cases"][key]["port"] for key in ("positive", "threshold")}:
            issues.append("Expected both ports that went down at the same instant.")
    if name == "Q7" and result.get("reason") != "time_required":
        issues.append("Expected a request for the explicit UTC event time.")
    return issues


def verify(client, settings, run, cases, source_checks, report_path):
    rows = []
    headers = {"X-API-Key": settings.api_key} if settings.api_key else {}
    for name, case in cases.items():
        response = client.post("/api/v1/query", json={"question": case.question}, headers=headers)
        try:
            payload = response.json()
        except ValueError:
            payload = {"error": "The agent returned a response that could not be read as JSON."}
        issues = problems(name, case, run, response.status_code, payload)
        result = payload.get("result") or {}
        rows.append({"case": name, "question": case.question, "expected_status": case.status,
                     "http_status": response.status_code, "status": result.get("status"),
                     "passed": not issues, "issues": issues, "response": payload})
        print(f"{name} {'PASS' if not issues else 'FAIL'} HTTP {response.status_code} {result.get('status')}", flush=True)
        for issue in issues:
            print(f"  {issue}", flush=True)
        failure = (result.get("event_correlation") or {}).get("failure")
        if failure:
            print(f"  {failure['stage']} {failure['code']}: {failure['message']}", flush=True)

    report = {
        "run_id": run["id"], "recorded_at": datetime.now(timezone.utc).isoformat(),
        "scenario_count": len(rows), "http_ok_count": sum(row["http_status"] == 200 for row in rows),
        "workflow_completed_count": sum(row["status"] == "completed" for row in rows),
        "passed_count": sum(row["passed"] for row in rows), "source_checks": source_checks, "scenarios": rows,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{report['passed_count']}/{len(rows)} assertions passed. Report saved to {report_path}")
    return 0 if report["passed_count"] == len(rows) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sim-url", default=os.environ.get("SIM_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--opensearch-url", default=os.environ.get("OPENSEARCH_URL", "http://127.0.0.1:9250"))
    parser.add_argument("--prometheus-url", default=os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090"))
    parser.add_argument("--run-id", help="reuse evidence from an existing simulator run")
    parser.add_argument("--case", choices=[f"Q{i}" for i in range(1, 8)], action="append")
    parser.add_argument("--report", type=Path, default=Path("testlogs/correlation_scenario_results.json"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--serve", type=int, metavar="PORT", help="print the questions and start the agent API")
    mode.add_argument("--prepare", type=Path, metavar="FILE",
                      help="prepare simulator evidence and save topology and questions for manual testing")
    args = parser.parse_args()
    if (args.serve is not None or args.prepare is not None) and args.case:
        parser.error("--case is for the automated checks")
    sim_url = args.sim_url.rstrip("/")

    with TemporaryDirectory(prefix="correlation-demo-") as folder:
        path = Path(folder) / "topology.json"
        try:
            topology = get_json(f"{sim_url}/correlation/topology")
            clusters = {row["cluster"] for row in topology}
            if len(clusters) != 1:
                raise RuntimeError("The simulator topology must identify one cluster.")
            cluster = clusters.pop()
            path.write_text(json.dumps(topology), encoding="utf-8")
            settings = config.Settings(
                _env_file=args.env_file, opensearch_url=args.opensearch_url, prometheus_url=args.prometheus_url,
                event_correlation_enabled=True, event_correlation_cluster=cluster,
                event_correlation_opensearch_cluster=cluster, event_correlation_prometheus_cluster=cluster,
                event_correlation_topology_path=str(path),
            )
            get_json(f"{settings.opensearch_url.rstrip('/')}/_cluster/health", auth=settings.opensearch_auth)
            run = simulator_run(sim_url, args.run_id)
            source_checks = wait_for_evidence(sim_url, run, settings)
        except ValidationError as exc:
            invalid_fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors())
            parser.exit(2, f"Invalid agent settings in the environment or {args.env_file}: {invalid_fields}\n")
        except (requests.RequestException, RuntimeError) as exc:
            parser.exit(2, f"Simulator setup failed: {exc}\n")

        cases = questions(run, source_checks["ingestion_time"])
        if args.prepare is not None:
            prepared = {
                "run_id": run["id"], "cluster": cluster, "mappings": topology,
                "questions": {name: case.question for name, case in cases.items()},
                "source_checks": source_checks,
            }
            args.prepare.parent.mkdir(parents=True, exist_ok=True)
            args.prepare.write_text(json.dumps(prepared, indent=2) + "\n", encoding="utf-8")
            print(f"Simulator run {run['id']} is ready. Saved topology and seven questions to {args.prepare}.")
            return 0

        config._settings = settings
        from run_server import app

        if args.serve is not None:
            import uvicorn
            for name, case in cases.items():
                print(f"{name} {case.question}")
            uvicorn.run(app, host="127.0.0.1", port=args.serve)
            return 0

        from fastapi.testclient import TestClient
        if args.case:
            cases = {name: cases[name] for name in args.case}
        with TestClient(app) as client:
            return verify(client, settings, run, cases, source_checks, args.report)


if __name__ == "__main__":
    raise SystemExit(main())
