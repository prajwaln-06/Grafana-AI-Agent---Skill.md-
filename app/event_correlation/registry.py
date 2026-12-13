"""Registry of the two index families used by the event-correlation workflow.

It uses the existing OpenSearch registry architecture unchanged (same JSON
schema, same `load_registry` validation, same `PatternEntry` type) but lives in
its own file. Adding these families to the shared `index_registry.json` was tried
and rejected: it changed existing generic behaviour (for example the plan cache
then treats entity-free fabric questions as ambiguous between more patterns) and
broke 26 existing tests. The families are queried only by this workflow.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from app.catalog.loader import CatalogLoadError, load_catalog
from app.catalog.schema import CatalogEntry, CatalogStatus
from app.event_correlation.errors import EventCorrelationError
from app.event_correlation.rules import METRIC_NAME
from app.opensearch_catalog.registry import IndexRegistry, PatternEntry, RegistryError, load_registry

EVENT_REGISTRY_PATH = Path(__file__).resolve().parent / "index_registry.json"
METRIC_CATALOG_PATH = Path(__file__).with_name("metric_catalog.json")
SKILLS_ROOT = Path(__file__).resolve().parents[2] / "skills"

PORTSTATE_PATTERN_ID = "slingshot_portstate"
JOBS_PATTERN_ID = "slurm_jobs"

_cached: IndexRegistry | None = None


def get_event_registry(path: Path | str = EVENT_REGISTRY_PATH, *, use_cache: bool = True) -> IndexRegistry:
    global _cached
    if use_cache and path == EVENT_REGISTRY_PATH and _cached is not None:
        return _cached
    reg = load_registry(path, skills_root=SKILLS_ROOT if path == EVENT_REGISTRY_PATH else None)
    if path == EVENT_REGISTRY_PATH:
        _cached = reg
    return reg


def require_pattern(registry: IndexRegistry, pattern_id: str) -> PatternEntry:
    """The enabled registered pattern, or RegistryError. The index searched is always the
    registered `index_pattern`; nothing else is ever queried."""
    entry = registry.get(pattern_id)
    if entry is None or not entry.enabled:
        raise RegistryError(f"pattern {pattern_id!r} is not an enabled event-correlation source")
    return entry


@lru_cache(maxsize=1)
def get_metric_entry(name: str, reference: str) -> CatalogEntry:
    """The exercise metric is approved for correlation's source scope."""
    try:
        metric = load_catalog(METRIC_CATALOG_PATH).get(name)
    except CatalogLoadError as exc:
        raise EventCorrelationError("The correlation metric catalog could not be loaded.",
                                    code="correlation_catalog_unavailable") from exc
    if metric is None or metric.reference_path != reference or metric.status != CatalogStatus.APPROVED.value:
        raise EventCorrelationError("The required metric is unavailable in the correlation catalog.",
                                    code="correlation_metric_unavailable")
    return metric


@lru_cache(maxsize=1)
def routing_sources() -> dict[str, dict]:
    """Offer the Router registered sources and their skill references."""
    registry = get_event_registry()
    sources = {}
    for stage, pattern_id in (("event_query", PORTSTATE_PATTERN_ID), ("job_query", JOBS_PATTERN_ID)):
        entry = require_pattern(registry, pattern_id)
        sources[stage] = {"data_source": "opensearch", "reference_path": entry.domain_reference,
                          "index": entry.index_pattern, "description": entry.description}
    try:
        metric = load_catalog(METRIC_CATALOG_PATH).get(METRIC_NAME)
    except CatalogLoadError:
        return sources
    if metric is not None and metric.status == CatalogStatus.APPROVED.value:
        sources["metric_query"] = {"data_source": "prometheus", "reference_path": metric.reference_path,
                                   "metric": metric.name, "description": metric.help}
    return sources
