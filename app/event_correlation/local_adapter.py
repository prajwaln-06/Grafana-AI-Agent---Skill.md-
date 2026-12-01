"""A local, in-memory stand-in for an OpenSearch data source (the document allows a local
search adapter or test fixture in place of a live source).

It implements `SearchPort` for the closed query template the workflow generates: a `bool`
filter of `term` and `range` leaves, `sort`, `size`, `_source` and `track_total_hits`. Any
other construct raises, so a query that uses something this adapter cannot evaluate is never
silently approximated. `field.keyword` paths read the parent field's value.
"""
from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Any, Iterable, Mapping

from app.event_correlation.errors import InvalidTimestampError
from app.event_correlation.timeutil import parse_utc
from app.opensearch_catalog.redaction import RedactionPolicy
from app import opensearch_client

_RANGE_OPS = {"gte": lambda a, b: a >= b, "gt": lambda a, b: a > b,
              "lte": lambda a, b: a <= b, "lt": lambda a, b: a < b}


class UnsupportedQueryError(ValueError):
    pass


class LocalSearchAdapter:
    endpoint = "local://in-memory"

    def __init__(self, documents: Iterable[tuple[str, str, Mapping[str, Any]]] = (), *,
                 mappings: Mapping[str, dict] | None = None, redaction_policy: RedactionPolicy | None = None):
        """documents: (concrete index name, document id, _source). mappings: index pattern ->
        `<pattern>/_mapping` response (absent pattern -> get_mapping returns None)."""
        self.documents = [(i, d, dict(s)) for i, d, s in documents]
        self.mappings = dict(mappings or {})
        self.redaction_policy = redaction_policy or RedactionPolicy()
        self.searches: list[tuple[str, dict]] = []
        self.mapping_requests: list[str] = []
        self.override: opensearch_client.ExecutionOutcome | None = None  # force a failure outcome
        self.raw_override: dict | None = None  # force a raw response body

    # -- SearchPort --
    def get_mapping(self, index_pattern: str) -> dict | None:
        self.mapping_requests.append(index_pattern)
        return self.mappings.get(index_pattern)

    def search(self, index_pattern: str, body: dict) -> opensearch_client.ExecutionOutcome:
        self.searches.append((index_pattern, body))
        if self.override is not None:
            return self.override
        if self.raw_override is not None:
            return opensearch_client.ExecutionOutcome(status="success", raw_body=self.raw_override)
        filters = ((body.get("query") or {}).get("bool") or {}).get("filter")
        if not isinstance(filters, list):
            raise UnsupportedQueryError("only a bool/filter query is supported")
        pool = [(i, d, s) for i, d, s in self.documents if fnmatchcase(i, index_pattern)]
        hits = [(i, d, s) for i, d, s in pool if all(self._matches(f, s) for f in filters)]
        for spec in reversed(body.get("sort") or []):
            (path, opts), = spec.items()
            desc = (opts.get("order") if isinstance(opts, dict) else opts) == "desc"
            hits.sort(key=lambda h: self._sort_key(self._value(h[2], path)), reverse=desc)
        total = len(hits)
        page = hits[: int(body.get("size", 10))]
        src_fields = body.get("_source")
        out = [{"_index": i, "_id": d,
                "_source": ({k: s[k] for k in src_fields if k in s} if isinstance(src_fields, list) else dict(s))}
               for i, d, s in page]
        raw = {"took": 1, "timed_out": False, "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0},
               "hits": {"total": {"value": total, "relation": "eq"} if body.get("track_total_hits") else None,
                        "hits": out}}
        if raw["hits"]["total"] is None:
            del raw["hits"]["total"]
        return opensearch_client.ExecutionOutcome(status="success" if out else "empty_result", raw_body=raw)

    # -- evaluation --
    @staticmethod
    def _value(source: Mapping[str, Any], path: str) -> Any:
        if path.endswith(".keyword") and path not in source:
            path = path[: -len(".keyword")]
        return source.get(path)

    @staticmethod
    def _sort_key(value: Any):
        try:
            return (0, parse_utc(value))
        except InvalidTimestampError:
            return (1, str(value))

    def _matches(self, clause: Any, source: Mapping[str, Any]) -> bool:
        if not isinstance(clause, dict) or len(clause) != 1:
            raise UnsupportedQueryError(f"unsupported filter clause: {clause!r}")
        (kind, body), = clause.items()
        (path, spec), = body.items()
        value = self._value(source, path)
        if kind == "term":
            return isinstance(value, str) and value == spec  # exact, case-sensitive
        if kind == "range":
            if not isinstance(spec, dict) or not spec or set(spec) - set(_RANGE_OPS):
                raise UnsupportedQueryError(f"unsupported range spec: {spec!r}")
            try:
                have = parse_utc(value)
                return all(_RANGE_OPS[op](have, parse_utc(bound)) for op, bound in spec.items())
            except InvalidTimestampError:
                return False
        raise UnsupportedQueryError(f"unsupported query clause {kind!r}")
