"""Query records and guarded execution through the existing OpenSearch client.

After stage validation, this module checks that the index is registered and that
the body uses only the supported query constructs, then calls `SearchPort.search`.
The production port wraps the existing
`app.opensearch_client.search`; tests and demos can supply a local adapter.

A query is reported as executed only if the port was actually called.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from app import opensearch_client
from app.config import Settings
from app.event_correlation.dataset import DatasetContext
from app.event_correlation.errors import InvalidTimestampError
from app.event_correlation.execution import ExecutionTrace, search_stage
from app.event_correlation.timeutil import format_utc, parse_utc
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


def strip_url_credentials(url: str) -> str:
    """An endpoint is echoed in the evidence; never echo credentials embedded in the URL."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if parts.port:
            host = f"{host}:{parts.port}"
        return urlunsplit((parts.scheme, host, "", "", ""))
    except ValueError:
        return "[unparseable endpoint]"


_URL_IN_DIAGNOSTIC = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_SECRET_IN_DIAGNOSTIC = re.compile(
    r"(\b(?:authorization|[a-z_-]*api[-_ ]?key|password|(?:access[-_ ]?)?token)\b\s*[:=]\s*"
    r"(?:bearer\s+|basic\s+)?)[^\s,;]+", re.IGNORECASE,
)


def source_diagnostic(error: str | None, policy: RedactionPolicy) -> str | None:
    if error is None:
        return None
    cleaned = _URL_IN_DIAGNOSTIC.sub("[backend URL]", str(error))
    return safe_diagnostic(_SECRET_IN_DIAGNOSTIC.sub(r"\1[redacted]", cleaned), policy)


class ClientSearchPort:
    """The existing OpenSearch client with bounded per-request timeouts."""

    def __init__(self, settings: Settings, trace: ExecutionTrace | None = None):
        self._s = settings
        self._trace = trace
        self.endpoint = strip_url_credentials(settings.opensearch_url)
        self.redaction_policy = RedactionPolicy(mask_usernames=settings.opensearch_redact_usernames,
                                                ip_mode=settings.opensearch_redact_ip_mode)

    def search(self, index_pattern: str, body: dict) -> opensearch_client.ExecutionOutcome:
        def request(timeout):
            return opensearch_client.search(self._s.opensearch_url, index_pattern, body,
                                            timeout=timeout, auth=self._s.opensearch_auth,
                                            filter_response=False)

        if self._trace is None:
            return request(self._s.opensearch_timeout_seconds)
        return self._trace.call(search_stage(index_pattern), "data_query", "/_search",
                                {"index": index_pattern, "body": body}, request,
                                self._s.opensearch_timeout_seconds)

    def get_mapping(self, index_pattern: str) -> dict | None:
        def request(timeout):
            options = {"raise_on_timeout": True} if self._trace is not None else {}
            return opensearch_client.get_field_mapping(self._s.opensearch_url, index_pattern,
                                                       timeout=timeout, auth=self._s.opensearch_auth, **options)

        if self._trace is None:
            return request(self._s.opensearch_timeout_seconds)
        return self._trace.call(search_stage(index_pattern), "mapping_discovery", "/_mapping",
                                {"index": index_pattern}, request, self._s.opensearch_timeout_seconds)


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


_RANGE_BOUNDS = frozenset({"gte", "gt", "lte", "lt"})
_MAX_FILTERS = 12


def _base_path(path: str) -> str:
    """The logical field behind a physical path (`Port.keyword` -> `Port`)."""
    return path[: -len(".keyword")] if path.endswith(".keyword") else path


def check_body(body: Any, entry: PatternEntry, *, fields: Any | None = None,
               max_size: int = MAX_SIZE) -> str | None:
    """Enforce the closed query template. Returns a problem description, or None if the body is
    exactly a template this workflow may send:

        {"track_total_hits": true, "size": N, "_source": <the registered projection, exactly>,
         "sort": [{<date field>: {"order": "asc"|"desc"}}],
         "query": {"bool": {"filter": [ {"term": {<exact field>: "<string>"}} |
                                        {"range": {<date field>: {gte|gt|lte|lt: "<UTC timestamp>"}}} ... ]}}}

    Every field path must be an approved one: with `fields` (the PhysicalFields resolved from the
    real mapping) term paths must be resolved exact-match paths and range/sort paths resolved date
    paths; without it, paths must at least belong to the registered pattern's queryable fields."""
    if not isinstance(body, dict):
        return "query body must be an object"
    if set(body) != _ALLOWED_TOP_KEYS:
        missing, extra = sorted(_ALLOWED_TOP_KEYS - set(body)), sorted(set(body) - _ALLOWED_TOP_KEYS)
        return f"the body must have exactly the template keys (missing {missing}, unexpected {extra})"
    if body["track_total_hits"] is not True:
        return "track_total_hits must be true (an exact total is needed to detect incomplete results)"
    size = body["size"]
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= max_size:
        return f"size must be an integer between 1 and {max_size}"
    projection = body["_source"]
    if (not isinstance(projection, list) or not all(isinstance(path, str) for path in projection)
            or len(projection) != len(entry.output_projection) or set(projection) != set(entry.output_projection)):
        return "`_source` must be exactly the registered output projection"

    if fields is not None:
        term_ok, date_ok = set(fields.term.values()), set(fields.range.values())
    else:
        term_ok = date_ok = None

    def term_allowed(path: str) -> bool:
        if term_ok is not None:
            return path in term_ok and _base_path(path) in entry.queryable_fields
        return _base_path(path) in entry.queryable_fields

    def date_allowed(path: str) -> bool:
        if date_ok is not None:
            return path in date_ok and path in entry.queryable_fields
        return path in entry.queryable_fields

    sort = body["sort"]
    if not isinstance(sort, list) or len(sort) != 1 or not isinstance(sort[0], dict) or len(sort[0]) != 1:
        return "sort must be a single {field: {order}} entry"
    (sort_path, sort_opts), = sort[0].items()
    if not isinstance(sort_path, str) or not date_allowed(sort_path):
        return f"sort field {sort_path!r} is not an approved date field of the registered pattern"
    if not isinstance(sort_opts, dict) or set(sort_opts) != {"order"} or sort_opts["order"] not in ("asc", "desc"):
        return "sort options must be exactly {\"order\": \"asc\" or \"desc\"}"

    query = body["query"]
    if not isinstance(query, dict) or set(query) != {"bool"} or not isinstance(query["bool"], dict) \
            or set(query["bool"]) != {"filter"}:
        return "query must be exactly {bool: {filter: [...]}}"
    flt = query["bool"]["filter"]
    if not isinstance(flt, list) or not flt or len(flt) > _MAX_FILTERS:
        return f"filter must be a list of 1 to {_MAX_FILTERS} clauses"
    for clause in flt:
        if not isinstance(clause, dict) or len(clause) != 1:
            return "each filter clause must have exactly one leaf"
        (kind, spec), = clause.items()
        if kind not in _ALLOWED_LEAVES:
            return "filter clauses may only be term or range"
        if not isinstance(spec, dict) or len(spec) != 1:
            return f"a {kind} clause must name exactly one field"
        (path, value), = spec.items()
        if not isinstance(path, str):
            return f"a {kind} clause field must be a string"
        if kind == "term":
            if not term_allowed(path):
                return f"term field {path!r} is not an approved exact-match field of the registered pattern"
            if not isinstance(value, str) or not value.strip():
                return f"term value for {path!r} must be a non-empty string"
        else:
            if not date_allowed(path):
                return f"range field {path!r} is not an approved date field of the registered pattern"
            if not isinstance(value, dict) or not value or set(value) - _RANGE_BOUNDS:
                return f"range on {path!r} may only use {sorted(_RANGE_BOUNDS)}"
            for bound in value.values():
                try:
                    parse_utc(bound, f"range bound on {path}")
                except InvalidTimestampError:
                    return f"range bound {bound!r} on {path!r} is not a UTC timestamp"
    return None


def check_evidence_filters(body: object, entry: PatternEntry, *, fields: Any, max_size: int,
                           terms: dict[str, str], ranges: dict[str, dict]) -> str | None:
    """Check meaning against the known inputs without generating a query body."""
    problem = check_body(body, entry, fields=fields, max_size=max_size)
    if problem:
        return problem
    actual = {"term": {}, "range": {}}
    for clause in body["query"]["bool"]["filter"]:
        (kind, spec), = clause.items()
        (path, value), = spec.items()
        if path in actual[kind]:
            return "Use one filter per field."
        actual[kind][path] = value
    if actual["term"] != terms or actual["range"] != ranges:
        return "Use only the required term and range predicates with the supplied fields, values, and bounds."
    return None


def _validate_response(raw: Any) -> str | None:
    """Validate the complete search response before consuming any nested metadata."""
    if not isinstance(raw, dict):
        return "the search response is not an object"
    shards = raw.get("_shards")
    if not isinstance(shards, dict):
        return "the search response has no `_shards` object"
    for key in ("total", "successful", "failed", "skipped"):
        if key == "skipped" and key not in shards:
            continue
        if type(shards.get(key)) is not int or not 0 <= shards[key]:
            return f"`_shards.{key}` must be a non-negative integer"
    if (shards["successful"] + shards["failed"] > shards["total"]
            or shards.get("skipped", 0) > shards["successful"]):
        return "`_shards` counters are inconsistent"
    if "failures" in shards and (not isinstance(shards["failures"], list)
                                 or not all(isinstance(item, dict) for item in shards["failures"])):
        return "`_shards.failures` must be an array of objects"
    for key in ("timed_out", "terminated_early"):
        if key in raw and not isinstance(raw[key], bool):
            return f"`{key}` must be a boolean"
    if "took" in raw and (type(raw["took"]) is not int or raw["took"] < 0):
        return "`took` must be a non-negative integer"
    hits_obj = raw.get("hits")
    if not isinstance(hits_obj, dict):
        return "the search response has no `hits` object"
    total = hits_obj.get("total")
    total_value = total.get("value") if isinstance(total, dict) else total
    if total is None:
        return "the search response has no `hits.total` (the query requires an exact total)"
    if isinstance(total_value, bool) or not isinstance(total_value, int) or total_value < 0:
        return "`hits.total` is not a valid count"
    if isinstance(total, dict) and total.get("relation") not in (None, "eq", "gte"):
        return "`hits.total.relation` is not recognised"
    rows = hits_obj.get("hits")
    if not isinstance(rows, list):
        return "`hits.hits` must be an array"
    for h in rows:
        if not isinstance(h, dict) or not isinstance(h.get("_source"), dict):
            return "hits must be objects with a `_source` object"
        for key in ("_index", "_id"):
            if key in h and not isinstance(h[key], str):
                return f"hit `{key}` must be a string"
    exact = not isinstance(total, dict) or total.get("relation") in (None, "eq")   # a scalar total is exact
    if exact and total_value < len(rows):
        return "`hits.total` is smaller than the number of rows returned"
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
               resolved_time_range: dict | None = None, fields: Any | None = None) -> SearchExecution:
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
    problem = check_body(query.body, entry, fields=fields)
    if problem:
        return not_run(f"query rejected before execution: {problem}")

    executed_query = replace(query, executed=True)  # from here the port is called
    try:
        outcome = port.search(entry.index_pattern, query.body)
    except Exception as exc:  # noqa: BLE001 -- an adapter failure is a source failure, not a crash
        msg = source_diagnostic(f"search call failed: {exc}", policy)
        return SearchExecution(query=executed_query, status="endpoint_error", error=msg,
                               block=block("endpoint_error", msg))
    if outcome.status not in OK_STATUSES:
        msg = source_diagnostic(outcome.error, policy)
        return SearchExecution(query=executed_query, status=outcome.status, error=msg,
                               block=block(outcome.status, msg))

    raw = outcome.raw_body if isinstance(outcome.raw_body, dict) else {}
    bad = _validate_response(raw)
    if bad:
        msg = f"The search response was malformed: {bad}"
        return SearchExecution(query=executed_query, status="endpoint_error", error=msg,
                               block=block("endpoint_error", msg))
    meta = response_metadata(raw, policy)
    for failure in meta.get("shard_failures", []):
        failure["detail"] = source_diagnostic(failure["detail"], policy)
    if all_shards_failed(raw):
        msg = "Every shard failed; no results are available."
        return SearchExecution(query=executed_query, status="endpoint_error", error=msg,
                               block=block("endpoint_error", msg, meta))
    raw_hits = raw["hits"].get("hits") or []
    hits = tuple(
        SourceHit(index=h.get("_index"), id=h.get("_id"),
                  source={k: h["_source"][k] for k in entry.output_projection if k in h["_source"]})
        for h in raw_hits)
    total, relation = _total(raw)
    size = query.body["size"]
    # The rows we hold are complete only if the source reports an EXACT total that equals them. A
    # non-exact relation (`gte`), a larger total, or (with no total) a full page all mean rows may be missing.
    if total is None:
        truncated = len(hits) >= size
    elif relation != "eq":
        truncated = True
    else:
        truncated = total > len(hits)
    meta["count"] = {"value": total, "relation": relation, "exact": relation == "eq"}
    meta["rows"] = {"returned": len(hits), "matched": total, "truncated": truncated}
    if (
        raw["_shards"]["successful"] + raw["_shards"]["failed"] != raw["_shards"]["total"]
    ):
        meta["partial"] = True
        meta["partial_reasons"].append("unaccounted_shards")
    status = PARTIAL if meta["partial"] else (SUCCESS if hits else EMPTY)
    if status == PARTIAL:
        msg = "The search was incomplete: " + ", ".join(meta["partial_reasons"]) + "."
        return SearchExecution(query=executed_query, status=PARTIAL, hits=hits, total=total,
                               total_relation=relation, truncated=truncated, error=msg,
                               block=block(PARTIAL, msg, meta))
    return SearchExecution(query=executed_query, status=status, hits=hits, total=total, total_relation=relation,
                           truncated=truncated, block=block(status, None, meta))
