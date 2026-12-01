"""Topology fixture loading and deterministic, time-valid lookup.

The mapping is a synthetic fixture (not a production index). A mapping applies to
an event when its cluster equals the dataset cluster, its `neighbor` equals the
event's `Neighbor` exactly, and `valid_from <= EventTimestamp < valid_until`.

The document's illustration that removing `h0` from a Neighbor yields a geoname is
deliberately NOT used: resolution always goes through the fixture.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from app.event_correlation.dataset import DatasetContext
from app.event_correlation.errors import InvalidRecordError
from app.event_correlation.models import (
    TimeComparison, TopologyMapping, TopologyResolution, TopologyStatus,
)
from app.event_correlation.rules import half_open_comparison
from app.event_correlation.timeutil import format_utc, parse_utc

VALIDITY_RULE = "valid_from <= EventTimestamp < valid_until"


class TopologyFixture:
    def __init__(self, mappings: Iterable[TopologyMapping]):
        self._mappings: tuple[TopologyMapping, ...] = tuple(sorted(
            mappings, key=lambda m: (m.cluster, m.neighbor, m.valid_from, m.valid_until, m.target)))

    def __len__(self) -> int:
        return len(self._mappings)

    @property
    def mappings(self) -> tuple[TopologyMapping, ...]:
        return self._mappings

    @classmethod
    def from_rows(cls, rows: Any) -> "TopologyFixture":
        if isinstance(rows, Mapping):
            if "mappings" not in rows:
                raise InvalidRecordError("topology fixture: expected a list of rows or an object with 'mappings'")
            rows = rows["mappings"]
        if not isinstance(rows, (list, tuple)):
            raise InvalidRecordError("topology fixture: rows must be a list")
        # A bad row fails the whole load: silently dropping rows would change lookup results.
        return cls(TopologyMapping.from_row(row, i) for i, row in enumerate(rows))

    @classmethod
    def from_json_file(cls, path: str | Path) -> "TopologyFixture":
        p = Path(path)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except OSError as exc:
            raise InvalidRecordError(f"topology fixture: cannot read {p}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise InvalidRecordError(f"topology fixture: {p} is not valid JSON: {exc}") from exc
        return cls.from_rows(data)

    def resolve(self, dataset: DatasetContext, neighbor: str, event_time: datetime | str) -> TopologyResolution:
        """Resolve `neighbor` for `dataset` at `event_time`.

        * one valid target                    -> RESOLVED
        * several valid, identical targets    -> RESOLVED (duplicates recorded as evidence)
        * several valid, differing targets    -> AMBIGUOUS (nothing is chosen)
        * none valid                          -> NO_MAPPING (nothing is invented)
        Rows of other clusters are never used; their count is reported.
        """
        if not isinstance(neighbor, str) or not neighbor.strip():
            raise InvalidRecordError("topology lookup: neighbor must be a non-empty string")
        event_dt = parse_utc(event_time, "topology lookup event time")

        same_neighbor = [m for m in self._mappings if m.neighbor == neighbor]
        in_scope = [m for m in same_neighbor if m.cluster == dataset.cluster]
        excluded = len(same_neighbor) - len(in_scope)

        comparisons: list[tuple[TopologyMapping, TimeComparison]] = [
            (m, half_open_comparison("topology mapping validity", VALIDITY_RULE,
                                     m.valid_from, event_dt, m.valid_until))
            for m in in_scope
        ]
        valid = tuple(m for m, c in comparisons if c.satisfied)
        targets = {m.target for m in valid}
        note = f" {excluded} mapping(s) for this neighbor in other clusters were excluded." if excluded else ""

        def build(status: TopologyStatus, mapping: TopologyMapping | None, message: str) -> TopologyResolution:
            return TopologyResolution(status=status, dataset=dataset, neighbor=neighbor, event_time=event_dt,
                                      mapping=mapping, valid_mappings=valid, comparisons=tuple(comparisons),
                                      excluded_other_cluster=excluded, message=message + note)

        at = format_utc(event_dt)
        if not valid:
            if in_scope:
                msg = (f"No mapping for neighbor {neighbor!r} in cluster {dataset.cluster!r} is valid at {at}; "
                       f"{len(in_scope)} mapping(s) exist outside their validity interval.")
            else:
                msg = f"No mapping for neighbor {neighbor!r} exists in cluster {dataset.cluster!r}."
            return build(TopologyStatus.NO_MAPPING, None, msg)
        if len(targets) > 1:
            return build(TopologyStatus.AMBIGUOUS, None,
                         f"{len(valid)} mappings for neighbor {neighbor!r} are valid at {at} and resolve to "
                         f"{len(targets)} different nodes; none was chosen.")
        extra = f" ({len(valid)} identical mapping rows)" if len(valid) > 1 else ""
        return build(TopologyStatus.RESOLVED, valid[0],
                     f"Neighbor {neighbor!r} resolved at {at}{extra}.")
