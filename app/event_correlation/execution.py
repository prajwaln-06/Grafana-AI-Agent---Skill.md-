"""Deadline and request audit for one correlation invocation."""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from threading import Lock
from time import monotonic
from typing import TypeVar

from app.event_correlation.errors import EventCorrelationError

T = TypeVar("T")
STAGES = ("event_query", "topology_lookup", "job_query", "metric_query")


class DeadlineExceeded(EventCorrelationError):
    code = "timeout"


class ExecutionTrace:
    def __init__(self, seconds: float):
        self.deadline = monotonic() + seconds
        self._lock = Lock()
        self._calls: list[dict] = []
        self._stages: list[str] = []
        self._stage = "configuration"
        self._closed = False

    def remaining(self) -> float:
        return max(0.0, self.deadline - monotonic())

    @property
    def active(self) -> bool:
        with self._lock:
            return bool(self._stages)

    def check(self, stage: str) -> None:
        with self._lock:
            if self._closed or self.remaining() <= 0:
                raise DeadlineExceeded(f"Correlation deadline exceeded during {self._stage}.")
            self._stage = stage
            if stage not in self._stages:
                self._stages.append(stage)

    def call(self, stage: str, kind: str, path: str, params: dict,
             operation: Callable[[float], T], timeout: float = float("inf"), *, retry: bool = False) -> T:
        with self._lock:
            budget = min(self.remaining(), timeout)
            if self._closed or budget <= 0:
                raise DeadlineExceeded(f"Correlation deadline exceeded during {self._stage}.")
            self._stage = stage
            if stage not in self._stages:
                self._stages.append(stage)
            call = {"stage": stage, "kind": kind, "path": path, "parameters": deepcopy(params),
                    "attempt": 2 if retry else 1, "retry": retry, "executed": True,
                    "timeout_seconds": round(budget, 6), "status": "started"}
            self._calls.append(call)
        try:
            result = operation(budget)
            status = getattr(result, "status", "success" if result is not None else "endpoint_error")
        except Exception as exc:
            self._finish(call, "timeout" if isinstance(exc, TimeoutError) else getattr(exc, "code", "endpoint_error"))
            raise
        self._finish(call, status)
        self.check(stage)
        return result

    def _finish(self, call: dict, status: str) -> None:
        with self._lock:
            if not self._closed:
                call["status"] = status if self.remaining() > 0 else "timeout"

    def snapshot(self) -> list[dict]:
        with self._lock:
            return deepcopy(self._calls)

    def timeout_details(self) -> tuple[str, list[dict], list[dict]]:
        with self._lock:
            self._closed = True
            for call in self._calls:
                if call["status"] == "started":
                    call["status"] = "timeout"
                    call["may_still_be_running"] = True
            stages = [{"stage": stage, "outcome": "timeout" if stage == self._stage else
                       "started" if stage in self._stages else "not_run"} for stage in STAGES]
            return self._stage, deepcopy(self._calls), stages


def search_stage(index_pattern: str) -> str:
    return "event_query" if index_pattern == "slingshot_portstate" else "job_query"


class TracedSearchAdapter:
    """Trace injected adapters, whose methods need not support transport timeouts."""

    def __init__(self, port, trace: ExecutionTrace):
        self._port = port
        self._trace = trace
        self.endpoint = port.endpoint
        self.redaction_policy = port.redaction_policy

    def get_mapping(self, index_pattern):
        return self._trace.call(search_stage(index_pattern), "mapping_discovery", "/_mapping",
                                {"index": index_pattern}, lambda _: self._port.get_mapping(index_pattern))

    def search(self, index_pattern, body):
        return self._trace.call(search_stage(index_pattern), "data_query", "/_search",
                                {"index": index_pattern, "body": body},
                                lambda _: self._port.search(index_pattern, body))


class TracedMetricAdapter:
    def __init__(self, port, trace: ExecutionTrace):
        self._port = port
        self._trace = trace
        self.endpoint = port.endpoint
        self.redaction_policy = port.redaction_policy

    def query_instant(self, promql, instant):
        return self._trace.call("metric_query", "data_query", "/api/v1/query",
                                {"query": promql, "time": instant.timestamp()},
                                lambda _: self._port.query_instant(promql, instant))
