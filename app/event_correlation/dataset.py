"""Dataset scope.

The source records and metric labels carry no cluster field. Cluster scope is
therefore supplied separately as dataset metadata. The agent validates the
operator's independent source assertions before joining records.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.event_correlation.errors import DatasetScopeError, InvalidRecordError

TRAINING_CLUSTER = "training-cluster"


@dataclass(frozen=True)
class DatasetContext:
    cluster: str

    def __post_init__(self) -> None:
        if not isinstance(self.cluster, str) or not self.cluster.strip():
            raise InvalidRecordError("dataset cluster must be a non-empty string")

    def require_same(self, other: "DatasetContext", what: str = "record") -> None:
        if self.cluster != other.cluster:
            raise DatasetScopeError(
                f"{what} is scoped to cluster {other.cluster!r} but the dataset is {self.cluster!r}"
            )

    def as_dict(self) -> dict:
        return {"cluster": self.cluster, "source": "dataset_metadata"}


def training_dataset() -> DatasetContext:
    return DatasetContext(TRAINING_CLUSTER)
