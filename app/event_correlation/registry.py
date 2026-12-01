"""Registry of the two index families used by the event-correlation workflow.

It uses the existing OpenSearch registry architecture unchanged (same JSON
schema, same `load_registry` validation, same `PatternEntry` type) but lives in
its own file. Adding these families to the shared `index_registry.json` was tried
and rejected: it changed existing generic behaviour (for example the plan cache
then treats entity-free fabric questions as ambiguous between more patterns) and
broke 26 existing tests. The families are queried only by this workflow.
"""
from __future__ import annotations

from pathlib import Path

from app.opensearch_catalog.registry import IndexRegistry, PatternEntry, RegistryError, load_registry

EVENT_REGISTRY_PATH = Path(__file__).resolve().parent / "index_registry.json"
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
