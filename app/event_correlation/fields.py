"""Physical field resolution from real mappings.

The data dictionary (schema.py) says which fields need an exact match LOGICALLY.
Whether that is `field` or `field.keyword` is a property of the actual index
mapping and is never assumed: it is derived from a `<index>/_mapping` response
with the existing field catalog (`build_field_catalog`). When the mapping cannot
support the required operation the resolution fails; no query is generated.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from app.event_correlation.errors import EventCorrelationError
from app.event_correlation.schema import fields_for
from app.opensearch_catalog.field_catalog import OP_RANGE, OP_TERM, build_field_catalog
from app.event_correlation.search import source_diagnostic
from app.opensearch_catalog.registry import PatternEntry


class FieldResolutionError(EventCorrelationError):
    code = "field_mapping_unresolved"


class MappingUnavailableError(FieldResolutionError):
    code = "mapping_unavailable"


def fetch_physical_fields(port, source: str, entry: PatternEntry, *, exact: tuple[str, ...],
                          dates: tuple[str, ...]) -> "PhysicalFields":
    """Fetch the real mapping through the port and resolve; a failed fetch is an error, not a guess."""
    try:
        mapping = port.get_mapping(entry.index_pattern)
    except Exception as exc:  # noqa: BLE001 -- any adapter failure is a typed mapping failure
        policy = getattr(port, "redaction_policy", None)
        detail = source_diagnostic(str(exc), policy) if policy is not None else type(exc).__name__
        raise MappingUnavailableError(f"fetching the mapping for {entry.index_pattern!r} failed ({detail}); "
                                      f"physical field names were not assumed",
                                      code="timeout" if isinstance(exc, TimeoutError) else getattr(exc, "code", None)) from exc
    if mapping is None:
        raise MappingUnavailableError(f"the mapping for {entry.index_pattern!r} could not be fetched; "
                                      f"physical field names were not assumed")
    return resolve_physical_fields(source, entry, mapping, exact=exact, dates=dates)


@dataclass(frozen=True)
class PhysicalFields:
    """logical field -> physical path, per operation the workflow needs."""
    pattern_id: str
    term: Mapping[str, str]    # exact-match fields -> the path to use in a `term` filter
    range: Mapping[str, str]   # date fields -> the path to use in a `range` filter

    def exact(self, logical: str) -> str:
        if logical not in self.term:
            raise FieldResolutionError(f"{logical!r} has no resolved exact-match field for {self.pattern_id!r}")
        return self.term[logical]

    def date(self, logical: str) -> str:
        if logical not in self.range:
            raise FieldResolutionError(f"{logical!r} has no resolved range field for {self.pattern_id!r}")
        return self.range[logical]

    def as_dict(self) -> dict:
        return {"pattern_id": self.pattern_id, "exact_match": dict(self.term), "range": dict(self.range)}


def resolve_physical_fields(source: str, entry: PatternEntry, mapping_response: object, *,
                            exact: tuple[str, ...], dates: tuple[str, ...]) -> PhysicalFields:
    """Resolve `exact` (term) and `dates` (range) logical fields of `source` against a real
    mapping response. Raises FieldResolutionError naming every field that cannot be resolved."""
    if not isinstance(mapping_response, dict) or not mapping_response:
        raise FieldResolutionError(f"no usable mapping was available for {entry.index_pattern!r}; "
                                   f"physical field names were not assumed")
    catalog = build_field_catalog(entry.pattern_id, mapping_response)
    if not catalog.usable:
        raise FieldResolutionError(f"the mapping for {entry.index_pattern!r} yielded no fields "
                                   f"({catalog.reason}); physical field names were not assumed")
    documented = {f.name for f in fields_for(source)}
    problems: list[str] = []
    term: dict[str, str] = {}
    rng: dict[str, str] = {}
    for logical in exact:
        if logical not in documented:
            problems.append(f"{logical} (not a documented field)")
            continue
        path = catalog.field_for(logical, OP_TERM)
        if path is None:
            problems.append(f"{logical} (no exact-match capability in the mapping)")
        else:
            term[logical] = path
    for logical in dates:
        if logical not in documented:
            problems.append(f"{logical} (not a documented field)")
            continue
        info = catalog.get(logical)
        path = catalog.field_for(logical, OP_RANGE)
        if path is None or info is None or info.family != "date":
            problems.append(f"{logical} (not a usable date field in the mapping)")
        else:
            rng[logical] = path
    if problems:
        raise FieldResolutionError(f"cannot resolve fields for {entry.index_pattern!r}: " + "; ".join(problems))
    return PhysicalFields(pattern_id=entry.pattern_id, term=term, range=rng)
