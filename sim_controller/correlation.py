"""Correlation scenarios driven by the existing simulator clock and scraper."""
from collections import deque
from datetime import datetime, timezone
from functools import lru_cache
import json
from math import ceil
import os
from pathlib import Path
import uuid

import yaml


METRIC = "congestion_rxcongestion_cassini_blockedpercentage"
WARMUP_SECONDS = 25
CASE_OFFSETS = {"positive": 0, "threshold": 0, "above": 8, "below": 12}


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def epoch(iso_timestamp):
    return datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00")).timestamp()


@lru_cache(maxsize=1)
def configured_ports():
    path = Path(os.environ.get("CONFIG_DIR", "/config")) / "topology.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    correlation = config["correlation"]
    ports = {}
    for name in CASE_OFFSETS:
        entry = correlation["ports"][name]
        identity = config["nodes"][entry["node"]]
        mapping = {key: correlation[key] for key in ("cluster", "slurm_server", "valid_from", "valid_until")}
        mapping.update({key: entry[key] for key in ("neighbor", "node_geoname", "slurm_node")})
        ports[name] = {
            "node": entry["node"], "port": identity["port"]["name"], "switch": identity["switch"],
            "mapping": mapping, "congestion": entry["congestion"],
        }
    if len({port["port"] for port in ports.values()}) != len(ports):
        raise ValueError("correlation scenarios require distinct full port identifiers")
    return ports


class CorrelationRun:
    def __init__(self, now, ports):
        self.id = uuid.uuid4().hex[:12]
        self.primary_time = ceil(now) + WARMUP_SECONDS
        self.start = now
        self.ports = ports
        self.cases = {}
        actions = []
        for name, offset in CASE_OFFSETS.items():
            port = ports[name]
            mapping = port["mapping"]
            at = self.primary_time + offset
            if not epoch(mapping["valid_from"]) <= at < epoch(mapping["valid_until"]):
                raise ValueError(f"no time-valid topology for {name} at {utc(at)}")
            job_id = f"{self.id}-{name}-overlap"
            self.cases[name] = {
                "port": port["port"], "switch": port["switch"], "neighbor": mapping["neighbor"],
                "event_time": utc(at), "job_id": job_id, "boundary_job_id": f"{self.id}-{name}-boundary",
                "slurm_node": mapping["slurm_node"], "slurm_server": mapping["slurm_server"],
                "source_value": port["congestion"],
            }
            # Slingshot records become available slightly after the occurrence.
            actions.append((at + 2, "portstate", name, {
                "Switch": port["switch"], "Port": port["port"], "PortType": "edge",
                "Neighbor": mapping["neighbor"], "PortState": "LinkDown",
                "EventTimestamp": utc(at), "TimeStamp": utc(at),
            }))
            for role, start, end in (
                ("before", at - 20, at - 5), ("boundary", at - 20, at),
                ("overlap", at - 20, at + 4), ("after", at + 1, at + 6),
            ):
                # The scheduler records each workload once its run completes.
                actions.append((end, "slurm_job", name, {
                    "server_name": mapping["slurm_server"], "job_id": f"{self.id}-{name}-{role}",
                    "job_name": "network_test", "nodes_assigned": [mapping["slurm_node"]],
                    "geoname": mapping["node_geoname"], "geolocation": mapping["node_geoname"],
                    "start_time": utc(start), "end_time": utc(end), "job_state": "COMPLETED", "exit_code": "0:0",
                }))
        self.pending = deque(sorted(actions, key=lambda action: action[0]))
        self.end = max(action[0] for action in actions)

    def advance(self, now, emit):
        while self.pending and self.pending[0][0] <= now:
            due, kind, name, doc = self.pending.popleft()
            emit(event_id=self.id, event_type="correlation", phase=kind, ts=due,
                 node=self.ports[name]["node"], record=doc)

    def public(self):
        return {
            "id": self.id, "cluster": self.ports["positive"]["mapping"]["cluster"],
            "state": "scheduled" if self.pending else "published",
            "event_time": utc(self.primary_time),
            "window_start": utc(self.primary_time - 5), "window_end": utc(self.primary_time + 10),
            "cases": self.cases,
        }

    def metrics(self, now):
        lines = [f"# TYPE {METRIC} gauge"]
        if self.start <= now <= self.end:
            for port in self.ports.values():
                # Prometheus assigns the stored timestamps at scrape time.
                labels = f'location={json.dumps(port["port"])},switch={json.dumps(port["switch"])}'
                lines.append(f'{METRIC}{{{labels}}} {port["congestion"]}')
        return "\n".join(lines) + "\n"
