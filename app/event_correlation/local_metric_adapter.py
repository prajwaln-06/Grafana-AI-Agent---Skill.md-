"""A local, in-memory stand-in for a Prometheus-compatible backend (the document allows a
local adapter or test fixture; a live Prometheus server is optional). Implements `MetricPort`.

It supports exactly the workflow's two closed expressions

    <metric>{location="<escaped value>"} > <number>              (the document's query)
    timestamp(<metric>{location="<escaped value>"})              (the raw-sample-time companion)

and raises `UnsupportedQueryError` for anything else, so a query it cannot evaluate is never
silently approximated. For the companion, the value of each point is the epoch time of the sample that was selected, exactly as
Prometheus's `timestamp()` of a plain selector (the metric name is dropped from the labels). Evaluation follows `query_range` semantics: the expression is evaluated at
`start, start+step, ... <= end` (both bounds included when the step divides the range). With
`lookback_seconds=0` (default) a sample is returned only at an evaluation time equal to its own
timestamp, i.e. evaluation time == sample time. With `lookback_seconds=N` the latest sample in
`(t-N, t]` is carried forward, as Prometheus does (default lookback 300 s); this exists to test
the carry-forward limitation, not to model a particular server.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from app import prometheus_client
from app.event_correlation.dataset import DatasetContext
from app.event_correlation.models import MetricSample
from app.opensearch_catalog.redaction import RedactionPolicy

_EXPR = re.compile(r'^(?P<metric>[A-Za-z_:][A-Za-z0-9_:]*)\{location="(?P<loc>(?:[^"\\]|\\.)*)"\} > (?P<thr>\d+(?:\.\d+)?)$')
_TS_EXPR = re.compile(r'^timestamp\((?P<metric>[A-Za-z_:][A-Za-z0-9_:]*)\{location="(?P<loc>(?:[^"\\]|\\.)*)"\}\)$')
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class UnsupportedQueryError(ValueError):
    pass


def _unescape(text: str) -> str:
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\":
            if i + 1 >= len(text) or text[i + 1] not in ('\\', '"'):
                raise UnsupportedQueryError("unsupported escape in label value")
            out.append(text[i + 1])
            i += 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


class LocalMetricAdapter:
    endpoint = "local://in-memory-prometheus"

    def __init__(self, samples: Iterable[Mapping[str, Any]] = (), *, dataset: DatasetContext | None = None,
                 lookback_seconds: int = 0, redaction_policy: RedactionPolicy | None = None):
        """samples: the document's flat sample shape (`metric`, `timestamp`, `value`, plus every
        label as a top-level key, `location` required)."""
        self.dataset = dataset or DatasetContext("training-cluster")
        self.samples = [MetricSample.from_source(s, self.dataset) for s in samples]
        self.lookback_seconds = lookback_seconds
        self.redaction_policy = redaction_policy or RedactionPolicy()
        self.queries: list[tuple[str, datetime, datetime, int]] = []
        # Faults for the PRIMARY (document) query:
        self.override: prometheus_client.ExecutionOutcome | None = None   # force an outcome
        self.raw_data_override: Any = None                                # force `raw_data` (status success)
        self.raises: Exception | None = None                              # force an exception
        self.step_widened = False                                         # report a widened step
        # Faults for the timestamp() COMPANION query:
        self.timestamp_supported = True                                   # False: the backend rejects timestamp()
        self.timestamp_override: prometheus_client.ExecutionOutcome | None = None
        self.timestamp_raw_data_override: Any = None
        self.timestamp_raises: Exception | None = None
        self.timestamp_step_widened = False

    def query_range(self, promql: str, start: datetime, end: datetime,
                    step_seconds: int) -> prometheus_client.ExecutionOutcome:
        self.queries.append((promql, start, end, step_seconds))
        ts_match = _TS_EXPR.match(promql)
        if ts_match:
            return self._companion(ts_match, start, end, step_seconds)
        if self.raises is not None:
            raise self.raises
        if self.override is not None:
            return self.override
        if self.raw_data_override is not None:
            return prometheus_client.ExecutionOutcome(status="success", raw_data=self.raw_data_override,
                                                      step_widened=self.step_widened)
        m = _EXPR.match(promql)
        if not m:
            raise UnsupportedQueryError(f"unsupported expression: {promql!r}")
        metric, location, threshold = m["metric"], _unescape(m["loc"]), float(m["thr"])
        if step_seconds <= 0 or end < start:
            raise UnsupportedQueryError("invalid range")

        result = []
        series = self._series(metric, location)
        for key in sorted(series):
            values = []
            t = start
            while t <= end:
                picked = self._at(series[key], t)
                if picked is not None and picked.value > threshold:   # the `> 75` filter, strict
                    values.append([t.timestamp(), _fmt(picked.value)])
                t += timedelta(seconds=step_seconds)
            if values:
                result.append({"metric": {"__name__": metric, **dict(key)}, "values": values})
        data = {"resultType": "matrix", "result": result}
        return prometheus_client.ExecutionOutcome(status="success" if result else "empty_result", raw_data=data,
                                                  step_widened=self.step_widened)

    def _series(self, metric: str, location: str) -> dict:
        series: dict[tuple[tuple[str, str], ...], list[MetricSample]] = {}
        for s in self.samples:
            if s.metric == metric and s.labels["location"] == location:
                series.setdefault(tuple(sorted(s.labels.items())), []).append(s)
        return series

    def _companion(self, m, start: datetime, end: datetime, step_seconds: int) -> prometheus_client.ExecutionOutcome:
        if self.timestamp_raises is not None:
            raise self.timestamp_raises
        if not self.timestamp_supported:
            return prometheus_client.ExecutionOutcome(
                status="endpoint_error", error='bad_data: unknown function with name "timestamp"')
        if self.timestamp_override is not None:
            return self.timestamp_override
        if self.timestamp_raw_data_override is not None:
            return prometheus_client.ExecutionOutcome(status="success", raw_data=self.timestamp_raw_data_override,
                                                      step_widened=self.timestamp_step_widened)
        series = self._series(m["metric"], _unescape(m["loc"]))
        result = []
        for key in sorted(series):
            values = []
            t = start
            while t <= end:
                picked = self._at(series[key], t)
                if picked is not None:   # no threshold: the plain selector, its sample time as the value
                    ms = round((picked.timestamp - _EPOCH).total_seconds() * 1000)
                    values.append([t.timestamp(), f"{ms // 1000}.{ms % 1000:03d}"])
                t += timedelta(seconds=step_seconds)
            if values:
                result.append({"metric": dict(key), "values": values})     # timestamp() drops __name__
        data = {"resultType": "matrix", "result": result}
        return prometheus_client.ExecutionOutcome(status="success" if result else "empty_result", raw_data=data,
                                                  step_widened=self.timestamp_step_widened)

    def _at(self, samples: list[MetricSample], t: datetime) -> MetricSample | None:
        if self.lookback_seconds <= 0:
            exact = [s for s in samples if s.timestamp == t]
            return exact[-1] if exact else None
        lo = t - timedelta(seconds=self.lookback_seconds)
        inside = [s for s in samples if lo < s.timestamp <= t]
        return max(inside, key=lambda s: s.timestamp) if inside else None


def _fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else repr(v)
