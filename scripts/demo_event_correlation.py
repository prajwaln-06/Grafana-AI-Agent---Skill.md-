"""Serve the checked-in synthetic sources on loopback and exercise the real query API."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
from threading import Thread
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import config, llm_client  # noqa: E402
from app.event_correlation.local_adapter import LocalSearchAdapter  # noqa: E402
from app.event_correlation.local_metric_adapter import LocalMetricAdapter  # noqa: E402
from app.event_correlation.metric_query import escape_label_value  # noqa: E402
from app.event_correlation import service  # noqa: E402
from app.event_correlation.schema import SLINGSHOT_PORTSTATE, SLURM_JOBS, fields_for  # noqa: E402

FIXTURES = ROOT / "docs" / "fixtures" / "event-correlation"
AT = "2026-07-21T18:15:00Z"


def fixture_source_query(stage: str, facts: dict) -> dict:
    """Return a fixture model response so the demo can run without a Gemini account."""
    if stage == "metric_query":
        location = escape_label_value(facts["location"])
        return {"query": f'{facts["metric"]}{{{facts["label"]}="{location}"}}[{facts["selector_window"]}]'}

    fields = facts["fields"]
    filters = [{"term": {fields["exact_match"][key]: value}} for key, value in facts["required_values"].items()]
    dates = fields["range"]
    if stage == "event_query":
        sort = dates["EventTimestamp"]
        filters.insert(0, {"range": {sort: {"gte": facts["window_start"], "lte": facts["window_end"]}}})
    elif stage == "job_query":
        sort = dates["start_time"]
        filters.extend(({"range": {sort: {"lte": facts["event_time"]}}},
                        {"range": {dates["end_time"]: {"gt": facts["event_time"]}}}))
    else:
        raise ValueError(f"Unexpected fixture stage {stage!r}")
    return {"query": {"track_total_hits": True, "size": facts["size"], "_source": facts["projection"],
                      "sort": [{sort: {"order": "asc"}}], "query": {"bool": {"filter": filters}}}}


def fixture_route(intent: service.Intent) -> dict:
    return {"matched_references": [{"reference_path": service.REFERENCE, "data_source": service.MODE}],
            service.MODE: {key: getattr(intent, key) for key in ("window_start", "window_end", "port", "switch", "neighbor")}}


def demo_model(prompt: str, **_kwargs):
    if prompt.startswith("Stage: "):
        stage = prompt.splitlines()[0].removeprefix("Stage: ")
        response = fixture_source_query(stage, json.loads(prompt.rsplit("\nValidated inputs:\n", 1)[1]))
    else:
        question = prompt.rsplit("User question: ", 1)[-1]
        # This stub is intended for the three documented demo questions only.
        if not question.startswith("Investigate Slingshot LinkDown on port '") or not question.endswith(AT):
            return llm_client.LLMResponse("", {"matched_references": []})
        response = fixture_route(service.Intent(AT, AT, port=question.split("'", 2)[1]))
    return llm_client.LLMResponse(json.dumps(response), response)


def sources():
    records = json.loads((FIXTURES / "records.json").read_text(encoding="utf-8"))
    mapping = {}
    for index, _, _ in records["documents"]:
        pattern = SLINGSHOT_PORTSTATE if index == SLINGSHOT_PORTSTATE else SLURM_JOBS
        properties = {field.name: {"type": "date" if field.type == "timestamp" else "keyword"}
                      for field in fields_for(pattern)}
        mapping.setdefault(pattern, {})[index] = {"mappings": {"properties": properties}}
    return records, mapping


@contextmanager
def demo_sources(records, mapping):
    search = LocalSearchAdapter(records["documents"], mappings=mapping)
    metric = LocalMetricAdapter(records["samples"])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def respond(self, payload, status=200):
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path.endswith("/_mapping"):
                self.respond(search.get_mapping(url.path[1:].removesuffix("/_mapping")))
            elif url.path == "/api/v1/query":
                params = parse_qs(url.query)
                instant = datetime.fromtimestamp(float(params["time"][0]), timezone.utc)
                result = metric.query_instant(params["query"][0], instant)
                self.respond({"status": "success", "data": result.raw_data})
            else:
                self.respond({"error": "Unrecognized synthetic resource"}, 404)

        def do_POST(self):
            url = urlsplit(self.path)
            if not url.path.endswith("/_search"):
                self.respond({"error": "Unrecognized synthetic resource"}, 404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            result = search.search(url.path[1:].removesuffix("/_search"), body)
            self.respond(result.raw_body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def verify(client):
    def ask(port):
        question = f"Investigate Slingshot LinkDown on port '{port}' at {AT}"
        response = client.post("/api/v1/query", json={"question": question})
        response.raise_for_status()
        return response.json()["result"]

    positive = ask("x1000c1r3j100p0")
    assert positive["status"] == "completed", positive
    evidence = positive["event_correlation"]
    assert evidence["topology"]["mapping"]["slurm_node"] == "nid033"
    assert [j["identity"]["job_id"] for j in evidence["jobs"]] == ["38646"]
    sample, = evidence["metric"]["series"][0]["samples"]
    assert (sample["timestamp"], sample["value"]) == ("2026-07-21T18:14:00Z", 100)
    assert [c["kind"] for c in positive["execution"]["requests"]] == [
        "mapping_discovery", "data_query", "mapping_discovery", "data_query", "data_query"]
    negative = ask("x1000c1r3j101p0")
    assert negative["status"] == "completed"
    metric = negative["event_correlation"]["metric"]
    assert metric["sampling"]["presence"] == "present_in_window" and metric["series"] == []
    assert ask("x1000c1r3j199p0")["status"] == "no_event"
    print("Synthetic API demo passed: positive correlation, value 75 excluded, wrong port returned no event.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", type=int, metavar="PORT", help="serve the synthetic query API on loopback")
    args = parser.parse_args()
    records, mapping = sources()
    with demo_sources(records, mapping) as endpoint:
        config._settings = config.Settings(
            _env_file=None, gemini_api_key="synthetic-demo", api_key="", opensearch_url=endpoint,
            prometheus_url=endpoint, opensearch_auth_username=None, opensearch_auth_password=None,
            event_correlation_enabled=True,
            event_correlation_cluster="training-cluster", event_correlation_opensearch_cluster="training-cluster",
            event_correlation_prometheus_cluster="training-cluster",
            event_correlation_topology_path=str(FIXTURES / "topology.json"),
        )
        llm_client.call_llm_json = demo_model
        from run_server import app

        if args.serve is not None:
            import uvicorn
            uvicorn.run(app, host="127.0.0.1", port=args.serve)
        else:
            from fastapi.testclient import TestClient
            client = TestClient(app)
            try:
                verify(client)
            finally:
                client.close()


if __name__ == "__main__":
    main()
