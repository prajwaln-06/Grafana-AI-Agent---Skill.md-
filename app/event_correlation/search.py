"""Query records and guarded execution through the existing OpenSearch client.

Queries are built deterministically in Python from closed templates (event_query.py,
job_query.py), not written by a model. Before anything is sent this module checks
that the index is the registered one and that the body only uses the template's
constructs, then calls `SearchPort.search`. The production port wraps the existing
`app.opensearch_client.search`; tests and demos can supply a local adapter.

A query is reported as executed only if the port was actually called.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Protocol

from app import opensearch_client
from app.config import Settings
from app.event_correlation.dataset import DatasetContext
from app.event_correlation.timeutil import format_utc
from app.opensearch_catalog.redaction import RedactionPolicy, safe_diagnostic
from app.opensearch_catalog.registry import PatternEntry
from app.opensearch_catalog.results import all_shards_failed, response_metadata

MAX_SIZE = 500
_ALLOWED_TOP_KEYS = frozenset({"query", "size", "sort", "_source", "track_total_hits"})
_ALLOWED_LEAVES = frozenset({"term", "range"})

SUCCESS = "success"
EMPTY = "empty_result"
PARTIAL = "partial"
NOT_EXECUTED = "not_executed"
OK_STATUSES = frozenset({SUCCESS, EMPTY})


class SearchPort(Protocol):
    endpoint: str
    redaction_policy: RedactionPolicy

    def search(self, index_pattern: str, body: dict) -> opensearch_client.ExecutionOutcome: ...

    def get_mapping(self, index_pattern: str) -> dict | None: ...


class ClientSearchPort:
    """The production port: the existing OpenSearch client with the app settings."""

    def __init__(self, settings: Settings):
        self._s = settings
        self.endpoint = settings.opensearch_url
        self.redaction_policy = RedactionPolicy(mask_usernames=settings.opensearch_redact_usernames,
                                                ip_mode=settings.opensearch_redact_ip_mode)

    def search(self, index_pattern: str, body: dict) -> opensearch_client.ExecutionOutcome:
        return opensearch_client.search(self._s.opensearch_url, index_pattern, body,
                                        timeout=self._s.opensearch_timeout_seconds, auth=self._s.opensearch_auth)

    def get_mapping(self, index_pattern: str) -> dict | None:
        return opensearch_client.get_field_mapping(self._s.opensearch_url, index_pattern,
                                                   timeout=self._s.opensearch_timeout_seconds,
                                                   auth=self._s.opensearch_auth)


@dataclass(frozen=True)
class GeneratedQuery:
    stage: str
    pattern_id: str
    index_pattern: str
    body: dict
    dataset: DatasetContext
    purpose: str
    executed: bool = False  # True only once the port was actually called

    def as_dict(self) -> dict:
        return {"stage": self.stage, "data_source": "opensearch", "pattern_id": self.pattern_id,
                "index": self.index_pattern, "cluster": self.dataset.cluster, "purpose": self.purpose,
                "query": self.body, "executed": self.executed}


@dataclass(frozen=True)
class SourceHit:
    index: str | None
    id: str | None
    source: dict  # projected to the registry's output_projection only


@dataclass(frozen=True)
class SearchExecution:
    query: GeneratedQuery
    status: str
    hits: tuple[SourceHit, ...] = ()
    total: int | None = None
    total_relation: str = "eq"
    truncated: bool = False
    error: str | None = None
    block: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in OK_STATUSES


def check_body(body: Any, entry: PatternEntry, *, max_size: int = MAX_SIZE) -> str | None:
    """Defence in depth for the Python-built templates: only a bool/filter of term and
    range leaves, a bounded size and an explicit `_source` list. Returns a problem or None."""
    if not isinstance(body, dict):
        return "query body must be an object"
    extra = set(body) - _ALLOWED_TOP_KEYS
    if extra:
        return f"unexpected top-level key(s) {sorted(extra)}"
    size = body.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= max_size:
        return f"size must be an integer between 1 and {max_size}"
    if not isinstance(body.get("_source"), list):
        return "`_source` must be an explicit field list"
    flt = ((body.get("query") or {}).get("bool") or {}).get("filter")
    if set((body.get("query") or {})) != {"bool"} or set(body["query"]["bool"]) != {"filter"} \
            or not isinstance(flt, list) or not flt:
        return "query must be a bool with a non-empty filter list"
    for clause in flt:
        if not isinstance(clause, dict) or len(clause) != 1 or next(iter(clause)) not in _ALLOWED_LEAVES:
            return "filter clauses may only be term or range"
    return None


def _total(raw: dict) -> tuple[int | None, str]:
    total = (raw.get("hits") or {}).get("total")
    if isinstance(total, dict) and isinstance(total.get("value"), int) and not isinstance(total.get("value"), bool):
        return total["value"], total.get("relation") or "eq"
    if isinstance(total, int) and not isinstance(total, bool):
        return total, "eq"
    return None, "unknown"


def _now() -> str:
    return format_utc(datetime.now(timezone.utc))


def run_search(port: SearchPort, entry: PatternEntry, query: GeneratedQuery, *,
               resolved_time_range: dict | None = None) -> SearchExecution:
    """Execute one generated query. Never raises for source problems: they are returned as a
    non-OK status so a dependent stage can stop. An empty result is `empty_result`, not a failure."""
    policy = port.redaction_policy

    def block(status: str, error: str | None = None, extra: dict | None = None) -> dict:
        out = {"execution_status": status, "resolved_time_range": resolved_time_range,
               "endpoint": port.endpoint, "fetched_at": _now()}
        if error is not None:
            out["error"] = error
        if extra:
            out["metadata"] = extra
        return out

    def not_run(reason: str) -> SearchExecution:
        return SearchExecution(query=query, status=NOT_EXECUTED, error=reason,
                               block=block(NOT_EXECUTED, reason))

    if query.index_pattern != entry.index_pattern or query.pattern_id != entry.pattern_id:
        return not_run("the query's index does not match the registered pattern; nothing was queried")
    problem = check_body(query.body, entry)
    if problem:
        return not_run(f"query rejected before execution: {problem}")

    executed_query = replace(query, executed=True)  # from here the port is called
    try:
        outcome = port.search(entry.index_pattern, query.body)
    except Exception as exc:  # noqa: BLE001 -- an adapter failure is a source failure, not a crash
        msg = safe_diagnostic(f"search call failed: {exc}", policy)
        return SearchExecution(query=executed_query, status="endpoint_error", error=msg,
                               block=block("endpoint_error", msg))
    if outcome.status not in OK_STATUSES:
        msg = safe_diagnostic(outcome.error, policy)
        return SearchExecution(query=executed_query, status=outcome.status, error=msg,
                               block=block(outcome.status, msg))

    raw = outcome.raw_body if isinstance(outcome.raw_body, dict) else {}
    meta = response_metadata(raw, policy)
    if all_shards_failed(raw):
        msg = "Every shard failed; no results are available."
        return SearchExecution(query=executed_query, status="endpoint_error", error=msg,
                               block=block("endpoint_error", msg, meta))
    raw_hits = (raw.get("hits") or {}).get("hits")
    if raw_hits is None:
        raw_hits = []
    if not isinstance(raw_hits, list) or not all(isinstance(h, dict) and isinstance(h.get("_source"), dict)
                                                 for h in raw_hits):
        msg = "The search response was malformed: hits must be objects with a `_source`."
        return SearchExecution(query=executed_query, status="endpoint_error", error=msg,
                               block=block("endpoint_error", msg, meta))
    hits = tuple(
        SourceHit(index=h.get("_index"), id=h.get("_id"),
                  source={k: h["_source"][k] for k in entry.output_projection if k in h["_source"]})
        for h in raw_hits)
    total, relation = _total(raw)
    size = query.body["size"]
    # Rows may be missing from what we hold if the source matched more than it returned
    # (or, with an unknown total, if the page is full).
    truncated = (total > len(hits)) if total is not None else len(hits) >= size
    meta["count"] = {"value": total, "relation": relation, "exact": relation == "eq"}
    meta["rows"] = {"returned": len(hits), "matched": total, "truncated": truncated}
    status = PARTIAL if meta["partial"] else (SUCCESS if hits else EMPTY)
    if status == PARTIAL:
        msg = "The search was incomplete: " + ", ".join(meta["partial_reasons"]) + "."
        return SearchExecution(query=executed_query, status=PARTIAL, hits=hits, total=total,
                               total_relation=relation, truncated=truncated, error=msg,
                               block=block(PARTIAL, msg, meta))
    return SearchExecution(query=executed_query, status=status, hits=hits, total=total, total_relation=relation,
                           truncated=truncated, block=block(status, None, meta))
