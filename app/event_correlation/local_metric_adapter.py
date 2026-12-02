"""A local, in-memory stand-in for a Prometheus-compatible backend (the document allows a
local adapter or test fixture; a live Prometheus server is optional). Implements `MetricPort`.

It supports exactly the workflow's closed expression

    <metric>{location="<escaped value>"} > <number>

and raises `UnsupportedQueryError` for anything else, so a query it cannot evaluate is never
silently approximated. Evaluation follows `query_range` semantics: the expression is evaluated at
`start, start+step, ... <= end` (both bounds included when the step divides the range). With
`lookback_seconds=0` (default) a sample is returned only at an evaluation time equal to its own
timestamp, i.e. evaluation time == sample time. With `lookback_seconds=N` the latest sample in
`(t-N, t]` is carried forward, as Prometheus does (default lookback 300 s); this exists to test
the carry-forward limitation, not to model a particular server.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from app import prometheus_client
from app.event_correlation.dataset import DatasetContext
from app.event_correlation.models import MetricSample
from app.opensearch_catalog.redaction import RedactionPolicy

_EXPR = re.compile(r'^(?P<metric>[A-Za-z_:][A-Za-z0-9_:]*)\{location="(?P<loc>(?:[^"\\]|\\.)*)"\} > (?P<thr>\d+(?:\.\d+)?)$')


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
        self.override: prometheus_client.ExecutionOutcome | None = None   # force an outcome
        self.raw_data_override: Any = None                                # force `raw_data` (status success)
        self.raises: Exception | None = None                              # force an exception
        self.step_widened = False                                         # report a widened step

    def query_range(self, promql: str, start: datetime, end: datetime,
                    step_seconds: int) -> prometheus_client.ExecutionOutcome:
        self.queries.append((promql, start, end, step_seconds))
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

        series: dict[tuple[tuple[str, str], ...], list[MetricSample]] = {}
        for s in self.samples:
            if s.metric == metric and s.labels["location"] == location:
                series.setdefault(tuple(sorted(s.labels.items())), []).append(s)

        result = []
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

    def _at(self, samples: list[MetricSample], t: datetime) -> MetricSample | None:
        if self.lookback_seconds <= 0:
            exact = [s for s in samples if s.timestamp == t]
            return exact[-1] if exact else None
        lo = t - timedelta(seconds=self.lookback_seconds)
        inside = [s for s in samples if lo < s.timestamp <= t]
        return max(inside, key=lambda s: s.timestamp) if inside else None


def _fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else repr(v)
