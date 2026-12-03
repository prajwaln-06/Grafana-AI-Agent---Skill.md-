"""In-memory stand-in for the dedicated Prometheus instant range-vector request."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
import re

from app import prometheus_client
from app.event_correlation.dataset import DatasetContext, training_dataset
from app.event_correlation.metric_query import SELECTOR_WINDOW, build_promql
from app.event_correlation.models import MetricSample
from app.event_correlation.rules import METRIC_NAME, METRIC_WINDOW
from app.opensearch_catalog.redaction import RedactionPolicy


class UnsupportedQueryError(ValueError):
    pass


class LocalMetricAdapter:
    endpoint = "local://in-memory-prometheus"

    def __init__(self, samples=(), *, dataset: DatasetContext | None = None,
                 redaction_policy: RedactionPolicy | None = None):
        self.dataset = dataset or training_dataset()
        self.samples = [MetricSample.from_source(s, self.dataset) for s in samples]
        self.redaction_policy = redaction_policy or RedactionPolicy()
        self.queries: list[tuple[str, datetime]] = []
        self.override = None
        self.raw_data_override = None
        self.raises = None

    def query_instant(self, promql: str, instant: datetime) -> prometheus_client.ExecutionOutcome:
        self.queries.append((promql, instant))
        if self.raises is not None:
            raise self.raises
        if self.override is not None:
            return self.override
        if self.raw_data_override is not None:
            return prometheus_client.ExecutionOutcome("success", raw_data=self.raw_data_override)
        match = re.fullmatch(rf'{METRIC_NAME}{{location="((?:[^"\\]|\\["\\])*)"}}\[{SELECTOR_WINDOW}\]', promql)
        if not match:
            raise UnsupportedQueryError("expected the dedicated range-vector selector")
        location = re.sub(r'\\(["\\])', r'\1', match[1])
        if promql != build_promql(location):
            raise UnsupportedQueryError("unsupported selector")
        lower = instant - METRIC_WINDOW - timedelta(milliseconds=2)
        series = defaultdict(list)
        for sample in self.samples:
            if (sample.metric == METRIC_NAME and sample.location == location
                    and lower < sample.timestamp <= instant):
                labels = {"__name__": sample.metric, **sample.labels}
                series[tuple(sorted(labels.items()))].append([sample.timestamp.timestamp(), str(sample.value)])
        result = [{"metric": dict(key), "values": sorted(values)} for key, values in sorted(series.items())]
        return prometheus_client.ExecutionOutcome("success" if result else "empty_result",
                                                   raw_data={"resultType": "matrix", "result": result})
