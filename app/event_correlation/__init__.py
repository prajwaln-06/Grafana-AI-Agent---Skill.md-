"""Slingshot event and Slurm job correlation (feature package).

Batch 1 provides the foundation: dataset scope, typed models, strict UTC
handling, the document's boundary rules, the data dictionary and the
time-valid topology lookup. Query generation and correlation follow in later
batches.
"""
from app.event_correlation.dataset import TRAINING_CLUSTER, DatasetContext, training_dataset
from app.event_correlation.errors import (
    DatasetScopeError, EventCorrelationError, InvalidRecordError, InvalidTimestampError, UnknownFieldError,
)
from app.event_correlation.models import (
    CorrelationResult, JobEvidence, MetricEvidence, MetricSample, SlingshotEvent, SlurmJob,
    TimeComparison, TopologyMapping, TopologyResolution, TopologyStatus,
)
from app.event_correlation.topology import TopologyFixture

__all__ = [
    "TRAINING_CLUSTER", "DatasetContext", "training_dataset", "DatasetScopeError", "EventCorrelationError",
    "InvalidRecordError", "InvalidTimestampError", "UnknownFieldError", "CorrelationResult", "JobEvidence",
    "MetricEvidence", "MetricSample", "SlingshotEvent", "SlurmJob", "TimeComparison", "TopologyMapping",
    "TopologyResolution", "TopologyStatus", "TopologyFixture",
]
