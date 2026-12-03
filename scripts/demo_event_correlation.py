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

from app import config  # noqa: E402
from app.event_correlation.local_adapter import LocalSearchAdapter  # noqa: E402
from app.event_correlation.local_metric_adapter import LocalMetricAdapter  # noqa: E402
from app.event_correlation.schema import SLINGSHOT_PORTSTATE, SLURM_JOBS, fields_for  # noqa: E402

FIXTURES = ROOT / "docs" / "fixtures" / "event-correlation"
AT = "2026-07-21T18:15:00Z"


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
