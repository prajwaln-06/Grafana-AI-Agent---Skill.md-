"""
guard.py

Deterministic canonicalisation + validation of a generated OpenSearch result
entry. Nothing here is advisory: a violation REJECTS the query and it never
reaches execution.

What it enforces
  * routing boundary -- the entry names a `pattern_id` from this request's
    context; the index string is looked up from the registry. A model-written
    `index` is accepted only if it equals the registered pattern exactly.
  * the live field catalog -- every field must exist live AND be registry-
    permitted AND support the operation used; text fields are used for exact
    match / grouping only through a mapping-confirmed keyword sub-field.
  * a closed query grammar (bool/term/terms/match/match_phrase/prefix/range/
    exists + the named severity condition) -- no scripts, query_string,
    wildcard/regexp, nested/join, runtime fields, paging.
  * a bounded time window -- exactly one range on the pattern's time field,
    both bounds, width <= the pattern's max_window. A longer window is
    REJECTED (code window_exceeds_max, with a user message); it is never
    shrunk or rewritten.
  * result bounds -- size, terms size, histogram buckets, total buckets,
    aggregation depth/count, track_total_hits, timeout, projection.

Canonicalisation = only (a) expanding the named severity condition, (b)
filling DOCUMENTED safe defaults when a key is absent, (c) for an analysed
text field used for exact match (term/terms/prefix) or sort, substituting the
keyword sub-field that the LIVE MAPPING CONFIRMS for that field and (d) for a
free-text match/match_phrase, also matching the phrase's other word forms
(tense/plural, see text_forms.py) so equivalent wordings give the same query.
All four are recorded in `applied`. Out-of-range values are rejected, not clamped. A
`.keyword` path is never INVENTED: a text field with no confirmed sub-field is
rejected for exact match, sort and grouping, and group-by/cardinality must name
the confirmed sub-field themselves.

Optional multi-step analyses (keys `intent` and `analysis`, see analysis.py for
the algorithms): the same rule applies. A parameter the model wrote is checked
against the registry's per-family `analyses` block and the analysis limits and
REJECTED (code analysis_invalid) when it is out of range -- never clamped. A
documented default (e.g. the absence `recent_window` derived from the registry
heartbeat settings, the context-window `before`/`after`) is filled only when the
key is absent, and recorded in `applied`. Simple questions carry neither key and
are checked exactly as before.

check_entry() is idempotent: feeding its output back in yields ok with no
further defaults applied.
"""
from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from app import time_utils
from app.opensearch_catalog import text_forms, timings
from app.opensearch_catalog.context import Limits, OpenSearchContext, PatternContext
from app.opensearch_catalog.field_catalog import (
    OP_EXISTS, OP_GROUP_BY, OP_MATCH, OP_METRIC, OP_RANGE, OP_SORT, OP_TERM, FieldInfo,
)
from app.opensearch_catalog.registry import (
    ANALYSIS_ABSENCE, ANALYSIS_CONTEXT_WINDOW, ANALYSIS_INGEST_LAG, ANALYSIS_RECURRENCE,
    ANALYSIS_TEXT_RATIO_SHORTFALL, ANALYSIS_TYPES, IntervalPair, parse_short_duration_seconds,
)
from app.opensearch_catalog.severity import (
    CONDITION_ABNORMAL, NAMED_CONDITIONS, SeverityConditionError, expand_abnormal_condition,
    severity_paths,
)

# ---- result codes ---------------------------------------------------------------------------

CODE_CONTEXT_UNAVAILABLE = "context_unavailable"
CODE_UNKNOWN_PATTERN = "unknown_pattern"
CODE_INDEX_MISMATCH = "index_mismatch"
CODE_FORBIDDEN_KEY = "forbidden_key"
CODE_UNKNOWN_FIELD = "unknown_field"
CODE_OPERATION_NOT_SUPPORTED = "operation_not_supported"
CODE_BAD_CLAUSE = "bad_clause"
CODE_BAD_VALUE = "bad_value"
CODE_GENERATED_SCORE_SORT = "generated_score_sort"
CODE_TIME_RANGE = "time_range_invalid"
CODE_WINDOW_EXCEEDS_MAX = "window_exceeds_max"
CODE_LIMIT = "limit_exceeded"
CODE_AGGREGATION = "aggregation_invalid"
CODE_SEVERITY = "severity_invalid"
CODE_PROJECTION = "projection_violation"
CODE_INTENT = "intent_invalid"
CODE_ANALYSIS = "analysis_invalid"

# Optional `intent` vocabulary: the five simple shapes of the domain overview, plus
# the analysis types. A simple intent is descriptive only (it changes no check).
SIMPLE_INTENTS = frozenset({"rows", "count", "top_n", "trend", "distinct"})
INTENTS = SIMPLE_INTENTS | ANALYSIS_TYPES

ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {"query", "size", "from", "sort", "aggs", "aggregations", "_source", "track_total_hits", "timeout"})

# Keys that must never appear as a DSL construct anywhere in a body (structural,
# field-agnostic; also enforced again by the executor). User-chosen aggregation and
# filter-bucket NAMES are not constructs and are not matched (see _scan_forbidden).
FORBIDDEN_KEYS = frozenset({
    "script", "script_fields", "script_score", "runtime_mappings", "function_score", "query_string",
    "simple_query_string", "regexp", "wildcard", "fuzzy", "more_like_this", "percolate", "pit",
    "search_after", "collapse", "highlight", "suggest", "rescore", "stored_fields", "docvalue_fields",
    "indices_boost", "post_filter", "inner_hits", "nested", "has_child", "has_parent", "parent_id",
    "geo_distance", "geo_bounding_box", "geo_shape", "terms_set", "span_near", "intervals",
    "distance_feature", "wrapper", "knn", "neural", "hybrid", "ext", "profile", "explain",
    "stats", "indices", "preference", "routing",
})

_WINDOW_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}
_INTERVAL_RE = re.compile(r"^([1-9][0-9]*)(s|m|h|d)$")
_TIMEOUT_RE = re.compile(r"^([1-9][0-9]*)(ms|s)$")
_AGG_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,40}$")
_MAX_MINIMUM_SHOULD_MATCH = 10
_BOOL_CLAUSES = ("must", "filter", "should", "must_not")
_MINIMUM_CLARIFICATION = "Please provide more distinct search terms or ask for any of the terms (minimum 1)."


class GuardError(Exception):
    def __init__(self, code: str, reason: str, user_message: str = ""):
        super().__init__(reason)
        self.code, self.reason, self.user_message = code, reason, user_message


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    code: str = ""
    reason: str = ""
    user_message: str = ""
    query: dict | None = None
    index: str | None = None
    pattern_id: str | None = None
    applied: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    window: dict | None = None
    estimated_buckets: int = 0
    approximate_aggregations: tuple[str, ...] = ()
    intent: str | None = None
    analysis: dict | None = None      # canonical analysis parameters (None = simple question)
    text_search: dict | None = None
    explicit_minimum: bool = False
    search_index: str | None = None


def _fail(code: str, reason: str, user_message: str = "") -> None:
    raise GuardError(code, reason, user_message)


# ---- structural (field-agnostic) check, shared with the executor ------------------------------------


_AGGS_KEYS = ("aggs", "aggregations")

# Where a dict's keys are user-chosen NAMES rather than DSL constructs:
#   _POS_AGG_NAMES      keys of an `aggs`/`aggregations` object   ({"stats": {"terms": ...}})
#   _POS_FILTER_NAMES   keys of a `filters` aggregation's inner `filters` object
# A name is never interpreted by OpenSearch as a construct, so it is not matched
# against FORBIDDEN_KEYS (an aggregation called `stats` or `routing` is legal);
# every VALUE under a name is still scanned in full.
_POS_BODY, _POS_AGG_NAMES, _POS_AGG_SPEC, _POS_FILTERS_BODY, _POS_FILTER_NAMES, _POS_OTHER = range(6)


def _scan_forbidden(node: Any, path: str = "", pos: int = _POS_BODY) -> str | None:
    if isinstance(node, dict):
        names = pos in (_POS_AGG_NAMES, _POS_FILTER_NAMES)
        for k, v in node.items():
            if not names and k in FORBIDDEN_KEYS:
                return f"{path}/{k}" if path else k
            if names:
                child = _POS_AGG_SPEC if pos == _POS_AGG_NAMES else _POS_OTHER
            elif pos in (_POS_BODY, _POS_AGG_SPEC) and k in _AGGS_KEYS and isinstance(v, dict):
                child = _POS_AGG_NAMES
            elif pos == _POS_AGG_SPEC and k == "filters" and isinstance(v, dict):
                child = _POS_FILTERS_BODY
            elif pos == _POS_FILTERS_BODY and k == "filters" and isinstance(v, dict):
                child = _POS_FILTER_NAMES
            else:
                child = _POS_OTHER
            hit = _scan_forbidden(v, f"{path}/{k}", child)
            if hit:
                return hit
    elif isinstance(node, list):
        for i, v in enumerate(node):
            # list items are never aggregation positions (filter/should lists, sort, _source)
            hit = _scan_forbidden(v, f"{path}[{i}]", _POS_OTHER)
            if hit:
                return hit
    return None


def structural_check(body: Any, limits: Limits) -> str | None:
    """A reason string if `body` violates a field-agnostic rule, else None.
    Used by check_entry() and by the executor as its first, network-free
    check, before the executor re-runs the full check_entry() against the live
    field view."""
    if not isinstance(body, dict) or not body:
        return "the query is not a non-empty DSL object"
    extra = set(body) - ALLOWED_TOP_LEVEL_KEYS
    if extra:
        return f"top-level key(s) not allowed: {sorted(extra)}"
    try:
        text = json.dumps(body)
    except (TypeError, ValueError):
        return "the query is not JSON-serialisable"
    if len(text) > limits.max_query_chars:
        return f"the query is larger than {limits.max_query_chars} characters"
    bad = _scan_forbidden(body)
    if bad:
        return (f"forbidden construct at {bad!r} (scripts, query_string, wildcard/regexp, "
                f"nested/join queries and runtime fields are not allowed)")
    size = body.get("size")
    if size is not None and (isinstance(size, bool) or not isinstance(size, int)
                             or size < 0 or size > limits.max_hits_size):
        return f"size must be an integer between 0 and {limits.max_hits_size}"
    frm = body.get("from")
    if frm not in (None, 0) or isinstance(frm, bool):
        return "paging with `from` is not allowed"
    return None


# ---- value helpers -------------------------------------------------------------------------------------


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _items(value: Any) -> list:
    return value if isinstance(value, list) else [value]


def _branch_key(branch: dict) -> str:
    """Compare canonical text clauses independently of analyzer-insensitive casing."""
    kind, leaf = next(iter(branch.items()))
    if kind in ("match", "match_phrase"):
        path, value = next(iter(leaf.items()))
        options = value if isinstance(value, dict) else {"query": value}
        value = {**options, "query": options["query"].casefold()}
        if value.get("operator") == "or":
            del value["operator"]
        branch = {kind: {path: value}}
    elif kind == "bool":
        # Scoring and filter contexts can be rewritten later in this pass.
        # A required predicate matches the same documents in either context.
        group = {key: sorted(_branch_key(child) for child in _items(value))
                 if key in _BOOL_CLAUSES else value for key, value in leaf.items()
                 if key not in ("must", "filter")}
        required = [_branch_key(item) for key in ("must", "filter") for item in _items(leaf.get(key, []))]
        if required:
            group["filter"] = sorted(required)
        branch = {kind: group}
    return json.dumps(branch, sort_keys=True)


def _branch_text(branch: dict) -> str:
    return next((text for _, text, _ in text_forms.text_searches(branch)), "")


def _positive_text(node: dict):
    for key in ("match", "match_phrase"):
        if key in node:
            yield _branch_text(node)
    if "bool" in node:
        for key in ("must", "filter", "should"):
            for child in _items(node["bool"].get(key, [])):
                yield from _positive_text(child)


def _text_context(node: dict, *, scoring: bool) -> bool:
    """Move required text to the appropriate context without changing what matches."""
    if "bool" not in node:
        return False
    group = node["bool"]
    changed = False
    for key in ("must", "filter", "should"):
        for child in _items(group.get(key, [])):
            changed = _text_context(child, scoring=scoring) or changed
    old, new = ("filter", "must") if scoring else ("must", "filter")
    children = _items(group.get(old, []))
    text = [child for child in children if next(_positive_text(child), None)]
    if text:
        remaining = [child for child in children if child not in text]
        if remaining:
            group[old] = remaining if isinstance(group[old], list) else remaining[0]
        else:
            del group[old]
        group[new] = _items(group.get(new, [])) + text
    return changed or bool(text)


def _search_summary(query: dict, thresholds: list, ranked: bool) -> dict | None:
    if thresholds:
        source, minimum, keywords = next((spec for spec in thresholds if spec[0] == "explicit"), thresholds[0])
    else:
        source, minimum = "none", None
        texts = tuple(_positive_text(query))
        keywords = tuple(dict.fromkeys(word for text in texts for word in text_forms.threshold_keywords(text))) or texts
    if not keywords:
        return None
    return {"keywords": list(keywords), "minimum_should_match": minimum, "source": source, "ranked": ranked}


# Range bounds that OpenSearch rounds UP when the expression is rounded (`/d`) or
# is a date with no time part: per the documented range-query rounding rules,
# `gte`/`lt` round down to the start of the unit and `lte`/`gt` round up to its
# last millisecond. Accounting for that keeps the measured window equal to what
# the cluster actually scans (e.g. `gte now-7d/d` + `lte now/d` is ~8 days, not 7).
# Offsets from the start of the day: an inclusive `lte` ends at 23:59:59.999; an
# exclusive `gt` of 23:59:59.999 is the same as an inclusive start at the next
# midnight, which is the instant used for the width.
_ROUND_UP_OFFSET = {"lte": timedelta(days=1) - timedelta(milliseconds=1), "gt": timedelta(days=1)}
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_bound(value: Any, now: datetime, where: str, key: str = "gte") -> datetime:
    """Resolves one range bound to a UTC instant. `key` (gte/gt/lte/lt) selects the
    rounding direction for a rounded (`/d`) or date-only bound; see _ROUND_UP_OFFSET."""
    if not isinstance(value, str) or not value.strip():
        _fail(CODE_TIME_RANGE, f"{where}: the time bound must be a date-math or ISO-8601 string")
    text = value.strip()
    up = _ROUND_UP_OFFSET.get(key)
    try:
        instant = time_utils.resolve_time(text, reference=now, allow_legacy_iso=True)
    except time_utils.TimeParseError as exc:
        _fail(CODE_TIME_RANGE, f"{where}: {exc}")
    rounded = _DATE_ONLY_RE.match(text) or (text.lower().startswith("now") and text.lower().endswith("/d"))
    return instant + up if up is not None and rounded else instant


def _canonical_date_bounds(bounds: dict, where: str) -> dict:
    """Resolve anchored offsets before sending DSL to OpenSearch."""
    result = dict(bounds)
    for operator, expression in bounds.items():
        try:
            fixed = time_utils.parse_fixed_time(expression)
        except time_utils.TimeParseError as exc:
            _fail(CODE_TIME_RANGE, f"{where}: {exc}")
        if fixed is not None and fixed.has_offset:
            result[operator] = fixed.instant.isoformat().replace("+00:00", "Z")
    return result


def _active_at_literal(body: Any, interval: IntervalPair | None) -> str | None:
    """Recognize the single approved top-level interval predicate."""
    if interval is None or not isinstance(body, dict):
        return None
    fields = {interval.start_field, interval.end_field}
    observed: dict[str, Any] = {}
    scoped = False
    for clause in [*_items(body.get("filter", [])), *_items(body.get("must", []))]:
        if not isinstance(clause, dict) or len(clause) != 1:
            continue
        (kind, leaf), = clause.items()
        if kind == "range" and isinstance(leaf, dict) and len(leaf) == 1 and fields.intersection(leaf):
            (path, bounds), = leaf.items()
            if path in observed:
                return None
            observed[path] = bounds
        elif kind in ("term", "terms", "match", "match_phrase", "prefix", "range", "exists"):
            if isinstance(leaf, dict) and leaf:
                path = leaf.get("field") if kind == "exists" else next(iter(leaf))
                scoped |= isinstance(path, str) and path not in fields
        elif kind == "named_condition":
            scoped = True
    start = observed.get(interval.start_field)
    end = observed.get(interval.end_field)
    if not scoped or not isinstance(start, dict) or set(start) != {"lte"} or end != {"gt": start["lte"]}:
        return None
    try:
        fixed = time_utils.parse_fixed_time(start["lte"])
    except time_utils.TimeParseError:
        return None
    return start["lte"] if fixed is not None else None


def _duration_text(seconds: float) -> str:
    seconds = int(round(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def extract_window(query: Any, time_field: str, now: datetime | None = None) -> dict | None:
    """The window of the (single) range clause on `time_field`, as
    {from_expression,to_expression,start,end,seconds}; None if there is none
    or it is not fully bounded/parseable. Never raises. Used by the executor
    to report the window actually queried."""
    now = now or datetime.now(timezone.utc)
    try:
        found: list[dict] = []

        def walk(n):
            if isinstance(n, dict):
                r = n.get("range")
                if isinstance(r, dict) and isinstance(r.get(time_field), dict):
                    found.append(r[time_field])
                for v in n.values():
                    walk(v)
            elif isinstance(n, list):
                for v in n:
                    walk(v)

        walk(query)
        if len(found) != 1:
            return None
        b = found[0]
        lo_key = "gte" if "gte" in b else "gt" if "gt" in b else None
        hi_key = "lte" if "lte" in b else "lt" if "lt" in b else None
        if not lo_key or not hi_key:
            return None
        start, end = _parse_bound(b[lo_key], now, "from", lo_key), _parse_bound(b[hi_key], now, "to", hi_key)
        return {"from_expression": b[lo_key], "to_expression": b[hi_key],
                "start": start.isoformat().replace("+00:00", "Z"),
                "end": end.isoformat().replace("+00:00", "Z"), "seconds": (end - start).total_seconds()}
    except Exception:  # noqa: BLE001 -- reporting helper, never fatal
        return None


# ---- the checker -------------------------------------------------------------------------------------------


class _Checker:
    def __init__(self, pc: PatternContext, limits: Limits, now: datetime):
        self.pc, self.entry, self.view, self.limits, self.now = pc, pc.entry, pc.view, limits, now
        self.applied: list[str] = []
        self.warnings: list[str] = []
        self.clauses = 0
        self.text_thresholds: list[tuple[str, int, tuple[str, ...]]] = []
        self.explicit_minimum = False
        self.expand_text = True
        self.time_ranges: list[dict] = []
        self.active_at: str | None = None
        self.window: dict | None = None
        self.approx: list[str] = []
        self.agg_count = 0
        self.group_by_effective = frozenset(self.view.group_by_fields.values())
        self.sev = self.entry.severity_semantics
        self.sev_paths = severity_paths(self.sev)
        # terms-aggregation size bounds; raised ONLY for the absence analysis
        self.terms_cap = limits.max_terms_size
        self.terms_default = limits.default_terms_size

    # -- fields ------------------------------------------------------------------------------------------------

    def info(self, path: Any, op: str, where: str) -> FieldInfo:
        if not isinstance(path, str) or not path:
            _fail(CODE_BAD_CLAUSE, f"{where}: a field name is required")
        info = self.view.allowed_fields.get(path)
        if info is None:
            base = path[: -len(".keyword")] if path.endswith(".keyword") else None
            base_info = self.view.allowed_fields.get(base) if base else None
            if path in self.view.missing_fields or (base and base in self.view.missing_fields):
                why = "is registered but is not present in the live mapping"
            else:
                why = "is not a field this index family permits"
            hint = ""
            if base_info is not None:
                hint = (f" {base!r} ({base_info.type}) has no `.keyword` sub-field in the live mapping; "
                        f"use {base!r} itself, with a value of its own type (for example a JSON boolean "
                        f"for a boolean field).")
            elif path in self.view.missing_fields or (base and base in self.view.missing_fields):
                text_fields = list(self.entry.role_paths("text"))
                hint = (f" Base field {(base or path)!r} is absent from the live cluster mapping; do not reference "
                        f"{(base or path)!r} or {path!r} in filters or aggregations — search the confirmed free-text "
                        f"field {text_fields} with match_phrase instead.")
            _fail(CODE_UNKNOWN_FIELD, f"{where}: field {path!r} {why}. Use only the listed fields.{hint}")
        if op not in info.ops:
            hint = ""
            if info.keyword_subfield and op in (OP_TERM, OP_GROUP_BY, OP_SORT):
                hint = f" Use its confirmed exact-match sub-field {info.keyword_subfield!r}."
            elif info.family == "text" and op in (OP_TERM, OP_GROUP_BY, OP_SORT):
                hint = " This text field has no confirmed keyword sub-field, so it can only be searched with match/match_phrase."
            elif info.conflict:
                hint = " Its mapping type differs between recent indices."
            _fail(CODE_OPERATION_NOT_SUPPORTED,
                  f"{where}: field {path!r} ({info.type}) does not support '{op}'.{hint}")
        return info

    def base_path(self, path: str) -> str:
        info = self.view.allowed_fields.get(path)
        return info.parent if info is not None and info.parent else path

    # -- clauses -------------------------------------------------------------------------------------------------

    def count_clauses(self, node: Any) -> int:
        """Reserve space for the entire input before expanding any text clause."""
        if not isinstance(node, dict):
            return 1
        if isinstance(node.get("bool"), dict):
            return 1 + sum(self.count_clauses(child) for key in _BOOL_CLAUSES if key in node["bool"]
                           for child in _items(node["bool"][key]))
        if node.get("named_condition") == CONDITION_ABNORMAL:
            try:
                expanded, _ = expand_abnormal_condition(self.entry, self.view)
            except SeverityConditionError:
                return 1  # reported by the normal clause check
            return self.count_clauses(expanded)
        return 1

    def count_agg_clauses(self, aggs: Any) -> int:
        count = 0
        if isinstance(aggs, dict):
            for spec in aggs.values():
                if not isinstance(spec, dict):
                    continue
                filters = spec.get("filters")
                if isinstance(filters, dict) and isinstance(filters.get("filters"), dict):
                    count += sum(self.count_clauses(node) for node in filters["filters"].values())
                count += self.count_agg_clauses(spec.get("aggs", spec.get("aggregations")))
        return count

    def clause(self, node: Any, where: str, depth: int, top: bool = False) -> dict:
        if not isinstance(node, dict) or len(node) != 1:
            _fail(CODE_BAD_CLAUSE, f"{where}: a clause must be an object with exactly one key")
        (kind, body), = node.items()
        if kind in ("match_phase", "match_phrases"):
            self.applied.append(f"{where}: canonicalised clause type typo {kind!r} to 'match_phrase'")
            kind = "match_phrase"
        handler = {
            "bool": self._bool, "term": self._term, "terms": self._terms, "match": self._match,
            "match_phrase": self._match, "prefix": self._prefix, "range": self._range,
            "exists": self._exists, "named_condition": self._named,
        }.get(kind)
        if handler is None:
            _fail(CODE_FORBIDDEN_KEY if kind in FORBIDDEN_KEYS else CODE_BAD_CLAUSE,
                  f"{where}: clause type {kind!r} is not allowed")
        w = f"{where}/{kind}"
        if kind == "bool":
            group = self._signal_group(body, w, depth)
            if group is not None:
                return group
            group = self._variant_group(body, w, depth)
            if group is not None:
                return group
            return {"bool": self._bool(body, w, depth)}
        if kind in ("match", "match_phrase"):
            return self._text_search(kind, body, w, depth)
        if kind == "named_condition":
            return self._named(body, w, depth)
        if kind == "range":
            return {"range": self._range(body, w, top)}
        if kind == "exists":
            return {"exists": self._exists(body, w)}
        return {kind: handler(body, w, kind)}

    def _bool(self, body: Any, where: str, depth: int, *, named_condition: bool = False) -> dict:
        if depth > self.limits.max_bool_depth:
            _fail(CODE_LIMIT, f"{where}: bool nesting deeper than {self.limits.max_bool_depth}")
        if not isinstance(body, dict) or not body:
            _fail(CODE_BAD_CLAUSE, f"{where}: bool must be a non-empty object")
        extra = set(body) - {"must", "filter", "should", "must_not", "minimum_should_match"}
        if extra:
            _fail(CODE_BAD_CLAUSE, f"{where}: unsupported bool key(s) {sorted(extra)}")
        out: dict[str, Any] = {}
        for key in _BOOL_CLAUSES:
            if key not in body:
                continue
            val = body[key]
            items = _items(val)
            if not items:
                _fail(CODE_BAD_CLAUSE, f"{where}/{key}: must not be empty")
            checked = []
            for i, child in enumerate(items):
                cw = f"{where}/{key}[{i}]"
                if key == "must_not" and self._mentions_severity(child) and self.sev is not None \
                        and self.sev.mode == "positive_abnormal":
                    _fail(CODE_SEVERITY,
                          f"{cw}: a must_not on a severity field is not allowed for this index family because it "
                          f"would treat every unrecognised or empty value as abnormal. Use "
                          f"{{\"named_condition\": \"{CONDITION_ABNORMAL}\"}} instead.")
                # Only the ROOT bool's direct filter/must children may hold the
                # time range (depth 1 = the root bool).
                threshold_count = len(self.text_thresholds)
                checked.append(self.clause(child, cw, depth + 1, top=(depth == 1 and key in ("filter", "must"))))
                if key == "must_not":
                    del self.text_thresholds[threshold_count:]
            out[key] = checked if isinstance(val, list) else checked[0]
        if "minimum_should_match" in body:
            m = body["minimum_should_match"]
            if type(m) is not int or not 0 <= m <= _MAX_MINIMUM_SHOULD_MATCH:
                _fail(CODE_BAD_VALUE, f"{where}: minimum_should_match must be an integer from 0 to "
                                      f"{_MAX_MINIMUM_SHOULD_MATCH}")
            branches = _items(out.get("should", []))
            if m > len(branches):
                _fail(CODE_BAD_VALUE, f"{where}: minimum_should_match {m} exceeds the {len(branches)} should clauses",
                      _MINIMUM_CLARIFICATION)
            if m > 1 and len({_branch_key(branch) for branch in branches}) != len(branches):
                _fail(CODE_BAD_VALUE, f"{where}: use distinct should clauses for minimum_should_match above 1",
                      _MINIMUM_CLARIFICATION)
            out["minimum_should_match"] = m
            if m and not named_condition:
                self.explicit_minimum = True
            words = tuple(text for branch in branches if (text := _branch_text(branch)))
            if m and words:
                self.text_thresholds.append(("explicit", m, words))
        elif "should" in out:
            out["minimum_should_match"] = 1
            self.applied.append(f"{where}: minimum_should_match 1 added so at least one should clause is required")
        return out

    def _mentions_severity(self, node: Any) -> bool:
        if isinstance(node, dict):
            for kind in ("term", "terms", "match", "match_phrase", "prefix", "exists"):
                leaf = node.get(kind)
                if isinstance(leaf, dict):
                    names = [leaf["field"]] if kind == "exists" and "field" in leaf else list(leaf)
                    if any(isinstance(n, str) and self.base_path(n) in self.sev_paths for n in names):
                        return True
            return any(self._mentions_severity(v) for v in node.values())
        if isinstance(node, list):
            return any(self._mentions_severity(v) for v in node)
        return False

    def _single_field(self, body: Any, where: str) -> tuple[str, Any]:
        if not isinstance(body, dict) or len(body) != 1:
            _fail(CODE_BAD_CLAUSE, f"{where}: expected exactly one field")
        (path, val), = body.items()
        return path, val

    def _scalar(self, info: FieldInfo, value: Any, where: str) -> Any:
        fam = info.family
        if fam in ("keyword", "text"):
            if not isinstance(value, str) or value == "" or len(value) > self.limits.max_term_chars:
                _fail(CODE_BAD_VALUE, f"{where}: value must be a non-empty string up to {self.limits.max_term_chars} chars")
        elif fam == "numeric":
            if not _is_num(value):
                _fail(CODE_BAD_VALUE, f"{where}: value must be a number for numeric field {info.path!r}")
        elif fam == "boolean":
            if not isinstance(value, bool):
                _fail(CODE_BAD_VALUE, f"{where}: value must be true or false for boolean field {info.path!r}")
        elif not isinstance(value, (str, int, float)) or isinstance(value, bool):
            _fail(CODE_BAD_VALUE, f"{where}: unsupported value type")
        return value

    def _check_severity_value(self, info: FieldInfo, value: Any, where: str) -> None:
        if self.sev is None or not isinstance(value, str):
            return
        base = self.base_path(info.path)
        f = self.sev.field(base)
        if f is None or value in f.known:
            return
        lowered = {k.lower(): k for k in f.known}
        if value.lower() in lowered:
            _fail(CODE_SEVERITY,
                  f"{where}: severity value {value!r} differs only in case from the stored value "
                  f"{lowered[value.lower()]!r}; compare the exact stored case.")
        self.warnings.append(f"{where}: {value!r} is not a documented value of {base!r} "
                             f"(documented: {sorted(f.known)}); it may match nothing")

    def _exact(self, path: Any, where: str) -> tuple[str, FieldInfo]:
        """Exact-match target for `path`. A text field is analysed, so a term
        on it would compare against tokens, not the stored value; the catalog's
        confirmed keyword sub-field is the exact-match path and is substituted
        deterministically and RECORDED (idempotent: the sub-field maps to itself)."""
        info = self.info(path, OP_TERM, where)
        if self.base_path(path) in self.entry.role_paths("text"):
            _fail(CODE_OPERATION_NOT_SUPPORTED,
                  f"{where}: {path!r} is the family's free-text field, which is search-only; use match or "
                  f"match_phrase (not term/terms/prefix)")
        eff = info.ops.get(OP_TERM, path)
        if eff != path:
            self.applied.append(f"{where}: exact match on analysed text field {path!r} applied to its confirmed "
                                f"keyword sub-field {eff!r}")
            return eff, self.info(eff, OP_TERM, where)
        return path, info

    def _term(self, body: Any, where: str, kind: str) -> dict:
        path, val = self._single_field(body, where)
        path, info = self._exact(path, where)
        if isinstance(val, dict):
            if set(val) != {"value"}:
                _fail(CODE_BAD_CLAUSE, f"{where}: only {{\"value\": ...}} is allowed")
            self._scalar(info, val["value"], where)
            self._check_severity_value(info, val["value"], where)
        else:
            self._scalar(info, val, where)
            self._check_severity_value(info, val, where)
        return {path: val}

    def _terms(self, body: Any, where: str, kind: str) -> dict:
        path, val = self._single_field(body, where)
        path, info = self._exact(path, where)
        if not isinstance(val, list) or not val:
            _fail(CODE_BAD_VALUE, f"{where}: terms needs a non-empty list of values (lookups are not allowed)")
        if len(val) > self.limits.max_terms_values:
            _fail(CODE_LIMIT, f"{where}: more than {self.limits.max_terms_values} values")
        for v in val:
            self._scalar(info, v, where)
            self._check_severity_value(info, v, where)
        return {path: val}

    def _match(self, body: Any, where: str, kind: str) -> dict:
        path, val = self._single_field(body, where)
        self.info(path, OP_MATCH, where)
        if self.base_path(path) not in self.entry.role_paths("text"):
            _fail(CODE_OPERATION_NOT_SUPPORTED,
                  f"{where}: match/match_phrase may only be used on the family's text field(s) "
                  f"{list(self.entry.role_paths('text'))}; use term/terms for exact values")
        text = val
        if isinstance(val, dict):
            allowed = {"query"} | ({"operator", "minimum_should_match"} if kind == "match" else set())
            if "query" not in val or set(val) - allowed:
                _fail(CODE_BAD_CLAUSE, f"{where}: only {sorted(allowed)} are allowed")
            if "operator" in val and val["operator"] not in ("and", "or"):
                _fail(CODE_BAD_VALUE, f"{where}: operator must be 'and' or 'or'")
            text = val["query"]
        if not isinstance(text, str) or not text.strip() or len(text) > self.limits.max_text_chars:
            _fail(CODE_BAD_VALUE, f"{where}: search text must be 1-{self.limits.max_text_chars} characters")
        if isinstance(val, dict) and "minimum_should_match" in val:
            minimum = val["minimum_should_match"]
            if type(minimum) is not int or not 1 <= minimum <= _MAX_MINIMUM_SHOULD_MATCH:
                _fail(CODE_BAD_VALUE, f"{where}: match minimum_should_match must be an integer from 1 to "
                                      f"{_MAX_MINIMUM_SHOULD_MATCH}")
            if val.get("operator", "or") != "or":
                _fail(CODE_BAD_VALUE, f"{where}: match minimum_should_match requires operator 'or'")
        return {path: val}

    # -- word-form tolerance for free-text search (text_forms.py) -------------------------------------------
    #
    # A match/match_phrase on the text role compares whole tokens and the text field is
    # not stemmed, so "System Overheated" never matches a message saying "System
    # Overheating". The clause is canonicalised into a `should` of the phrase's word-form
    # variants (minimum_should_match 1), identical for every wording of the same words,
    # and RECORDED in `applied`. The expanded group is recognised on a re-check and
    # accepted unchanged (idempotent). Clause and depth budgets are counted exactly as
    # if the group had been written by hand; when it would not fit, the phrase is
    # searched as written and a warning says so (never a rejection).

    def _text_search(self, kind: str, body: Any, where: str, depth: int) -> dict:
        leaf = self._match(body, where, kind)
        (path, val), = leaf.items()
        text = val["query"] if isinstance(val, dict) else val
        if kind == "match":
            options = val if isinstance(val, dict) else {}
            if options.get("operator") == "and":
                return {kind: leaf}
            minimum = options.get("minimum_should_match")
            if minimum is not None or self.limits.text_default_msm_enabled:
                threshold = self._threshold(path, text, options, minimum, where, depth)
                if threshold is not None:
                    return threshold
            return {kind: leaf}
        variants = text_forms.phrase_variants(text)
        if len(variants) < 2:
            return {kind: leaf}
        if (not self._can_expand(depth, len(variants))
                or any(len(v) > self.limits.max_text_chars for v in variants)):
            self.warnings.append(f"{where}: {text!r} is searched exactly as written; its other word forms were "
                                 f"not added because the query is at its size limits, so a different tense or "
                                 f"plural in the stored message will not match")
            return {kind: leaf}
        self.clauses += len(variants)
        should = [{kind: {path: ({**val, "query": v} if isinstance(val, dict) else v)}} for v in variants]
        others = [v for v in variants if v != text]
        self.applied.append(f"{where}: text search {text!r} also matches its other word forms {others} "
                            f"(tense/plural), so the wording of the question does not change the result")
        return {"bool": {"should": should, "minimum_should_match": 1}}

    def _can_expand(self, depth: int, extra_clauses: int) -> bool:
        return (self.expand_text and depth <= self.limits.max_bool_depth
                and self.clauses + extra_clauses <= self.limits.max_clauses)

    def _threshold(self, path: str, text: str, options: dict, minimum: int | None,
                   where: str, depth: int) -> dict | None:
        keywords, negatives, unsupported = text_forms.threshold_negation(text)
        if not keywords:
            _fail(CODE_BAD_VALUE, f"{where}: no meaningful positive search words remain", _MINIMUM_CLARIFICATION)
        if minimum is None and len(keywords) <= 1 and not negatives and not unsupported:
            return None
        # Different inflections of one word must not occupy two should slots.
        distinct = {}
        for word in keywords:
            branch = text_forms.signal_branch(path, word)
            distinct.setdefault(_branch_key(branch), (word, branch))
        keywords = tuple(word for word, _ in distinct.values())
        branches = [branch for _, branch in distinct.values()]
        source = "explicit" if minimum is not None else "default"
        if source == "explicit":
            self.explicit_minimum = True
        if minimum is None:
            n = len(keywords)
            if n > 1:
                minimum = min(n, _MAX_MINIMUM_SHOULD_MATCH, max(2, math.floor(self.limits.text_default_msm_ratio * n)))
                self.applied.append(f"{where}: default minimum_should_match {minimum} of {n} meaningful words applied")
        if minimum is not None and minimum > len(keywords):
            _fail(CODE_BAD_VALUE, f"{where}: minimum_should_match {minimum} exceeds the {len(keywords)} "
                                  "distinct positive search words", _MINIMUM_CLARIFICATION)
        if unsupported:
            self.warnings.append(f"{where}: negation is not supported inside a threshold search unless it "
                                 "immediately precedes a single alphanumeric keyword")
        cleaned = " ".join(keywords)
        # A case fold can grow some Unicode words. Keep their original casing in a
        # native fallback when the folded spelling would exceed the input limit.
        if len(cleaned) > self.limits.max_text_chars:
            cleaned = text_forms.threshold_spelling(text, keywords)
            self.warnings.append(f"{where}: original text kept because its case-folded form exceeds the text limit")
        if cleaned != text or options.get("operator") != "or":
            self.applied.append(f"{where}: normalised search words and operator for the text threshold")
        native = {"match": {path: {"query": cleaned, "operator": "or"}}}
        if minimum is not None:
            native["match"][path]["minimum_should_match"] = minimum
            self.text_thresholds.append((source, minimum, keywords))
        # Reserve the Boolean wrapper and the exclusions independently of the preferred threshold form.
        wrapper = 1 + len(negatives)
        if negatives and (not self._can_expand(depth, wrapper)
                          or any(len(word) > self.limits.max_text_chars for word in negatives)):
            self.warnings.append(f"{where}: negation is not supported inside this threshold search at the query limits")
            negatives = ()
        positive = native
        signal_depth = depth + bool(negatives)
        extra = len(branches) + (wrapper if negatives else 0)
        if minimum is not None and minimum >= 2:
            if (len(branches) <= _MAX_MINIMUM_SHOULD_MATCH and self._can_expand(signal_depth, extra)
                    and all(len(_branch_text(branch)) <= self.limits.max_text_chars for branch in branches)):
                positive = {"bool": {"should": branches, "minimum_should_match": minimum}}
                self.clauses += len(branches)
                self.applied.append(f"{where}: minimum_should_match applied across {len(branches)} keyword signals")
            else:
                self.warnings.append(f"{where}: per-keyword threshold expansion exceeds the query limits; "
                                     "the simple match applies the minimum to analyzed terms")
        if not negatives:
            return positive
        self.clauses += wrapper
        self.applied.append(f"{where}: excluded {', '.join(negatives)} with must_not")
        excluded = [{"match": {path: {"query": word, "operator": "or", "minimum_should_match": 1}}}
                    for word in negatives]
        return {"bool": {"must": [positive], "must_not": excluded}}

    def _signal_group(self, body: Any, where: str, depth: int) -> dict | None:
        if not isinstance(body, dict) or set(body) != {"should", "minimum_should_match"}:
            return None
        items, minimum = body["should"], body["minimum_should_match"]
        if (not isinstance(items, list) or type(minimum) is not int
                or not 2 <= minimum <= len(items) <= _MAX_MINIMUM_SHOULD_MATCH):
            return None
        signals = [text_forms.signal_keyword(item) for item in items]
        if any(signal is None for signal in signals) or len({path for path, _ in signals}) != 1:
            return None
        if depth > self.limits.max_bool_depth:
            _fail(CODE_LIMIT, f"{where}: bool nesting deeper than {self.limits.max_bool_depth}")
        if len({_branch_key(branch) for branch in items}) != len(items):
            _fail(CODE_BAD_VALUE, f"{where}: use distinct keyword signals for minimum_should_match above 1",
                  _MINIMUM_CLARIFICATION)
        for i, branch in enumerate(items):
            (kind, leaf), = branch.items()
            self._match(leaf, f"{where}/should[{i}]/{kind}", kind)
        self.text_thresholds.append(("explicit", minimum, tuple(word for _, word in signals)))
        self.explicit_minimum = True
        return {"bool": body}

    def _variant_group(self, body: Any, where: str, depth: int) -> dict | None:
        """The canonical output of `_text_search`, re-checked: each member is
        validated as an ordinary text clause and the group is kept as is. None
        when `body` is not exactly such a group (it is then an ordinary bool)."""
        if not isinstance(body, dict) or set(body) != {"should", "minimum_should_match"} \
                or type(body["minimum_should_match"]) is not int or body["minimum_should_match"] != 1:
            return None
        items = body["should"]
        if not isinstance(items, list) or len(items) < 2:
            return None
        kinds, paths, shapes, texts = set(), set(), set(), []
        for it in items:
            if not isinstance(it, dict) or len(it) != 1:
                return None
            (k, leaf), = it.items()
            if k != "match_phrase" or not isinstance(leaf, dict) or len(leaf) != 1:
                return None
            (p, v), = leaf.items()
            if isinstance(v, dict):
                if set(v) != {"query"} or not isinstance(v["query"], str):
                    return None
                shapes.add(tuple(sorted((a, b) for a, b in v.items() if a != "query")))
                texts.append(v.get("query"))
            else:
                shapes.add(None)
                texts.append(v)
            kinds.add(k)
            paths.add(p)
        if len(kinds) != 1 or len(paths) != 1 or len(shapes) != 1 or depth > self.limits.max_bool_depth \
                or not text_forms.is_variant_group(texts):
            return None
        for i, it in enumerate(items):
            (k, leaf), = it.items()
            self._match(leaf, f"{where}/should[{i}]/{k}", k)
        return {"bool": {"should": copy.deepcopy(items), "minimum_should_match": 1}}

    def _prefix(self, body: Any, where: str, kind: str) -> dict:
        path, val = self._single_field(body, where)
        path, info = self._exact(path, where)
        if info.family != "keyword":
            _fail(CODE_OPERATION_NOT_SUPPORTED, f"{where}: prefix needs an exact-match (keyword) field")
        text = val["value"] if isinstance(val, dict) and set(val) == {"value"} else val
        if not isinstance(text, str) or not text or "*" in text or "?" in text or len(text) > self.limits.max_term_chars:
            _fail(CODE_BAD_VALUE, f"{where}: prefix must be a plain non-empty string without wildcard characters")
        return {path: val}

    def _exists(self, body: Any, where: str) -> dict:
        if not isinstance(body, dict) or set(body) != {"field"}:
            _fail(CODE_BAD_CLAUSE, f"{where}: expected {{\"field\": <path>}}")
        self.info(body["field"], OP_EXISTS, where)
        return body

    def _range(self, body: Any, where: str, top: bool) -> dict:
        path, val = self._single_field(body, where)
        info = self.info(path, OP_RANGE, where)
        if not isinstance(val, dict) or not val or set(val) - {"gte", "gt", "lte", "lt"}:
            _fail(CODE_BAD_CLAUSE, f"{where}: range supports only gte/gt/lte/lt")
        interval = self.entry.interval
        if top and self.active_at is not None and path in (interval.start_field, interval.end_field):
            if info.family != "date":
                _fail(CODE_TIME_RANGE, f"{where}: the declared interval fields must be dates in the live mapping")
            return {path: _canonical_date_bounds(val, where)}
        if path == self.entry.time_field:
            if not top:
                _fail(CODE_TIME_RANGE,
                      f"{where}: the time range must be a direct child of the top-level bool filter/must, "
                      f"and there must be exactly one")
            self.time_ranges.append(val)
            return {path: _canonical_date_bounds(val, where)}
        else:
            if info.family == "date":
                _fail(CODE_TIME_RANGE, f"{where}: only the time field {self.entry.time_field!r} may be range-filtered by date")
            for v in val.values():
                if not _is_num(v):
                    _fail(CODE_BAD_VALUE, f"{where}: range bounds must be numbers")
        return {path: val}

    def _named(self, body: Any, where: str, depth: int) -> dict:
        if not isinstance(body, str) or body not in NAMED_CONDITIONS:
            _fail(CODE_BAD_CLAUSE, f"{where}: unknown named condition {body!r}")
        try:
            clause, warns = expand_abnormal_condition(self.entry, self.view)
        except SeverityConditionError as e:
            _fail(CODE_SEVERITY, f"{where}: {e}")
        self.warnings.extend(warns)
        self.applied.append(f"expanded named_condition '{body}' using the family's documented severity definition")
        return {"bool": self._bool(clause["bool"], where, depth, named_condition=True)}

    # -- time window ------------------------------------------------------------------------------------------------

    def resolve_window(self) -> dict:
        tf = self.entry.time_field
        if self.active_at is not None:
            instant = _parse_bound(self.active_at, self.now, "active-at instant").isoformat().replace("+00:00", "Z")
            return {"mode": "active_at", "start": instant, "end": instant, "seconds": 0}
        if len(self.time_ranges) != 1:
            _fail(CODE_TIME_RANGE,
                  f"the query needs exactly one range on the time field {tf!r} as a direct child of the "
                  f"top-level bool filter/must (found {len(self.time_ranges)})",
                  "I need a bounded time range to search. Please say how far back to look (for example "
                  "\"the last 24 hours\").")
        b = self.time_ranges[0]
        lo = "gte" if "gte" in b else "gt" if "gt" in b else None
        hi = "lte" if "lte" in b else "lt" if "lt" in b else None
        if lo is None or hi is None or ("gte" in b and "gt" in b) or ("lte" in b and "lt" in b):
            _fail(CODE_TIME_RANGE, f"the {tf!r} range must have exactly one lower and one upper bound",
                  "I need both a start and an end for the time range. Please say how far back to look.")
        start = _parse_bound(b[lo], self.now, "time range lower bound", lo)
        end = _parse_bound(b[hi], self.now, "time range upper bound", hi)
        if end < start or (end == start and (lo, hi) != ("gte", "lte")):
            _fail(CODE_TIME_RANGE, "the time range ends before it starts")
        width = (end - start).total_seconds()
        cap = self.entry.max_window_seconds
        window = {"from_expression": b[lo], "to_expression": b[hi],
                  "start": start.isoformat().replace("+00:00", "Z"), "end": end.isoformat().replace("+00:00", "Z"),
                  "seconds": width, "max_seconds": cap, "max_window": self.entry.max_window}
        if width > cap:
            _fail(CODE_WINDOW_EXCEEDS_MAX,
                  f"time window of {_duration_text(width)} exceeds the maximum of {self.entry.max_window} for "
                  f"{self.entry.pattern_id!r}",
                  f"The time range you asked for (about {_duration_text(width)}) is longer than the "
                  f"{self.entry.max_window} maximum for this log source. I have not changed it. "
                  f"Please narrow it to {self.entry.max_window} or less (for example, the last 24 hours).")
        return window

    # -- aggregations --------------------------------------------------------------------------------------------------

    def aggs(self, node: Any, where: str, depth: int, window_seconds: float) -> tuple[dict, int]:
        if not isinstance(node, dict) or not node:
            _fail(CODE_AGGREGATION, f"{where}: aggs must be a non-empty object")
        if depth > self.limits.max_agg_depth:
            _fail(CODE_LIMIT, f"{where}: aggregations nested deeper than {self.limits.max_agg_depth}")
        out, total = {}, 0
        for name, spec in node.items():
            if not _AGG_NAME_RE.match(str(name)):
                _fail(CODE_AGGREGATION, f"{where}: aggregation name {name!r} must be letters/digits/underscore")
            self.agg_count += 1
            if self.agg_count > self.limits.max_aggs:
                _fail(CODE_LIMIT, f"more than {self.limits.max_aggs} aggregations")
            canon, est = self._one_agg(name, spec, f"{where}/{name}", depth, window_seconds)
            out[name] = canon
            total += est
        return out, total

    def _one_agg(self, name: str, spec: Any, where: str, depth: int, window_seconds: float) -> tuple[dict, int]:
        if not isinstance(spec, dict):
            _fail(CODE_AGGREGATION, f"{where}: aggregation must be an object")
        subs_key = next((k for k in ("aggs", "aggregations") if k in spec), None)
        kinds = [k for k in spec if k not in ("aggs", "aggregations")]
        if len(kinds) != 1:
            _fail(CODE_AGGREGATION, f"{where}: exactly one aggregation type is required")
        kind, body = kinds[0], spec[kinds[0]]
        if not isinstance(body, dict):
            _fail(CODE_AGGREGATION, f"{where}/{kind}: must be an object")
        metric = kind in ("cardinality", "min", "max", "avg", "sum", "value_count")
        if metric and subs_key:
            _fail(CODE_AGGREGATION, f"{where}: a {kind} aggregation cannot have sub-aggregations")
        n_buckets = 1
        if kind == "terms":
            canon_body, n_buckets = self._terms_agg(body, f"{where}/terms")
        elif kind == "date_histogram":
            canon_body, n_buckets = self._histogram(body, f"{where}/date_histogram", window_seconds)
        elif kind == "filters":
            canon_body, n_buckets = self._filters(body, f"{where}/filters", depth)
        elif metric:
            canon_body = self._metric(kind, body, f"{where}/{kind}")
        else:
            _fail(CODE_AGGREGATION, f"{where}: aggregation type {kind!r} is not allowed")
        canon: dict[str, Any] = {kind: canon_body}
        sub_est = 1
        if subs_key:
            subs, sub_est = self.aggs(spec[subs_key], f"{where}/aggs", depth + 1, window_seconds)
            canon["aggs"] = subs
            if subs_key == "aggregations":
                self.applied.append("renamed `aggregations` to `aggs`")
        if kind == "cardinality":
            self.approx.append(name)
        return canon, n_buckets * max(1, sub_est)

    def _terms_agg(self, body: dict, where: str) -> tuple[dict, int]:
        extra = set(body) - {"field", "size", "order", "min_doc_count"}
        if extra:
            _fail(CODE_AGGREGATION, f"{where}: unsupported key(s) {sorted(extra)}")
        field_ = body.get("field")
        self.info(field_, OP_GROUP_BY, where)
        if field_ not in self.group_by_effective:
            _fail(CODE_AGGREGATION,
                  f"{where}: {field_!r} may not be grouped on for this index family (free text, identifiers and "
                  f"fields outside the group-by list are excluded). Allowed: {sorted(self.group_by_effective)}")
        out = dict(body)
        if "size" not in body:
            out["size"] = self.terms_default
            self.applied.append(f"terms size defaulted to {self.terms_default}")
        size = out["size"]
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= self.terms_cap:
            _fail(CODE_LIMIT, f"{where}: size must be an integer from 1 to {self.terms_cap}")
        if "order" in body:
            o = body["order"]
            if not (isinstance(o, dict) and len(o) == 1 and next(iter(o)) in ("_count", "_key")
                    and next(iter(o.values())) in ("asc", "desc")):
                _fail(CODE_AGGREGATION, f"{where}: order must be {{\"_count\"|\"_key\": \"asc\"|\"desc\"}}")
        if "min_doc_count" in body:
            m = body["min_doc_count"]
            if isinstance(m, bool) or not isinstance(m, int) or m < 0:
                _fail(CODE_AGGREGATION, f"{where}: min_doc_count must be a non-negative integer")
        return out, size

    def _histogram(self, body: dict, where: str, window_seconds: float) -> tuple[dict, int]:
        if self.active_at is not None:
            _fail(CODE_TIME_RANGE, f"{where}: a date histogram needs a bounded range on the time field")
        extra = set(body) - {"field", "fixed_interval", "min_doc_count"}
        if extra:
            _fail(CODE_AGGREGATION, f"{where}: unsupported key(s) {sorted(extra)}")
        if body.get("field") != self.entry.time_field:
            _fail(CODE_AGGREGATION, f"{where}: date_histogram must use the time field {self.entry.time_field!r}")
        self.info(body["field"], OP_RANGE, where)
        m = _INTERVAL_RE.match(str(body.get("fixed_interval", "")))
        if not m:
            _fail(CODE_AGGREGATION, f"{where}: fixed_interval is required, like '5m', '1h' or '1d'")
        interval = int(m.group(1)) * _WINDOW_UNITS[m.group(2)]
        buckets = math.ceil(window_seconds / interval)
        if buckets > self.limits.max_histogram_buckets:
            need = math.ceil(window_seconds / self.limits.max_histogram_buckets)
            _fail(CODE_LIMIT,
                  f"{where}: {body['fixed_interval']!r} over this window gives {buckets} buckets (maximum "
                  f"{self.limits.max_histogram_buckets}); use an interval of at least {_duration_text(need)}")
        if "min_doc_count" in body and body["min_doc_count"] not in (0, 1):
            _fail(CODE_AGGREGATION, f"{where}: min_doc_count must be 0 or 1")
        return dict(body), max(1, buckets)

    def _filters(self, body: dict, where: str, depth: int) -> tuple[dict, int]:
        if set(body) != {"filters"} or not isinstance(body["filters"], dict) or not body["filters"]:
            _fail(CODE_AGGREGATION, f"{where}: expected {{\"filters\": {{name: clause, ...}}}}")
        if len(body["filters"]) > self.limits.max_filters_buckets:
            _fail(CODE_LIMIT, f"{where}: more than {self.limits.max_filters_buckets} filters")
        out = {}
        for fname, clause in body["filters"].items():
            if not _AGG_NAME_RE.match(str(fname)):
                _fail(CODE_AGGREGATION, f"{where}: filter name {fname!r} must be letters/digits/underscore")
            out[fname] = self.clause(clause, f"{where}/{fname}", depth + 1)
        return {"filters": out}, len(out)

    def _metric(self, kind: str, body: dict, where: str) -> dict:
        if set(body) != {"field"}:
            _fail(CODE_AGGREGATION, f"{where}: only {{\"field\": <path>}} is allowed")
        path = body["field"]
        if kind in ("cardinality", "value_count"):
            if path not in self.group_by_effective:
                info = self.view.allowed_fields.get(path)
                if info is None or OP_METRIC not in info.ops:
                    _fail(CODE_AGGREGATION, f"{where}: {path!r} must be an exact-match group-by path"
                                            f"{' or numeric field' if kind == 'value_count' else ''}: "
                                            f"{sorted(self.group_by_effective)}")
            self.info(path, OP_EXISTS, where)
        elif kind in ("min", "max") and path == self.entry.time_field:
            self.info(path, OP_RANGE, where)
        else:
            self.info(path, OP_METRIC, where)
        return dict(body)


# ---- public entry point -----------------------------------------------------------------------------------------------


@timings.measure("guard_ms")
def check_entry(entry: dict, ctx: OpenSearchContext, *, now: datetime | None = None,
                followup_of: str | None = None, generated: bool = False,
                _expand_text: bool = True) -> GuardResult:
    """Validate and canonicalise ONE result entry (data_source 'opensearch').

    `followup_of` is set only by the executor for a query that Python built for an
    analysis (analysis.py). Such a query is checked by exactly the same rules; the
    only difference is that `intent`/`analysis` are not read from it and, for
    'absence', the terms size may go up to the analysis maximum.
    `generated` is set at the model boundary, before a guard-owned sort can exist."""
    now = now or datetime.now(timezone.utc)
    pid = entry.get("pattern_id") if isinstance(entry, dict) else None
    try:
        if ctx is None or ctx.error:
            _fail(CODE_CONTEXT_UNAVAILABLE,
                  "OpenSearch context is unavailable" + (f": {ctx.error}" if ctx and ctx.error else ""))
        if not isinstance(pid, str) or pid not in ctx.patterns:
            _fail(CODE_UNKNOWN_PATTERN,
                  f"`pattern_id` {pid!r} is missing or was not selected for this request "
                  f"(available: {sorted(ctx.patterns)}); the index is chosen by pattern_id, never written by the model")
        pc = ctx.patterns[pid]
        if not pc.usable:
            _fail(CODE_CONTEXT_UNAVAILABLE,
                  f"live field discovery is not available for {pid!r} ({pc.view.discovery_status}"
                  f"{': ' + pc.view.reason if pc.view.reason else ''}); no query is built from unconfirmed fields")
        supplied = entry.get("index")
        if supplied not in (None, "", pc.entry.index_pattern):
            _fail(CODE_INDEX_MISMATCH,
                  f"`index` {supplied!r} does not equal the registered pattern for {pid!r}; omit `index` and let "
                  f"the system set it")
        limits = ctx.limits
        query = entry.get("query")
        reason = structural_check(query, limits)
        if reason:
            code = CODE_FORBIDDEN_KEY if "forbidden" in reason or "not allowed" in reason else CODE_LIMIT \
                if "larger" in reason or "size" in reason else CODE_BAD_CLAUSE
            _fail(code, reason)

        ck = _Checker(pc, limits, now)
        ck.expand_text = _expand_text
        body = copy.deepcopy(query)
        out: dict[str, Any] = {}

        if followup_of is None:
            intent, atype = _intent_and_type(entry, pc)
        else:
            intent, atype = None, None
        if ANALYSIS_ABSENCE in (atype, followup_of):
            ck.terms_cap = limits.analysis_max_terms
            ck.terms_default = limits.analysis_max_terms

        # query
        q = body.get("query")
        if not isinstance(q, dict) or set(q) != {"bool"}:
            _fail(CODE_TIME_RANGE, "the query must be a top-level bool query containing the time range in `filter`",
                  "I need a bounded time range to search. Please say how far back to look.")
        input_clauses = ck.count_clauses(q) + ck.count_agg_clauses(body.get("aggs", body.get("aggregations")))
        ck.clauses = input_clauses
        if input_clauses > limits.max_clauses:
            _fail(CODE_LIMIT, f"the query has more than {limits.max_clauses} clauses")
        if atype is None and followup_of is None:
            ck.active_at = _active_at_literal(q["bool"], pc.entry.interval)
        out["query"] = ck.clause(q, "query", 1)
        window = ck.resolve_window()

        # aggregations
        has_aggs = "aggs" in body or "aggregations" in body
        est = 0
        if has_aggs:
            if "aggs" in body and "aggregations" in body:
                _fail(CODE_AGGREGATION, "give either `aggs` or `aggregations`, not both")
            raw_aggs = body.get("aggs", body.get("aggregations"))
            if "aggregations" in body:
                ck.applied.append("renamed `aggregations` to `aggs`")
            if isinstance(raw_aggs, dict) and len(raw_aggs) != 1:
                _fail(CODE_AGGREGATION, "exactly ONE top-level aggregation is supported per query; to break a "
                                          "grouping down by a second field, NEST the second `terms` inside the "
                                          "first one's `aggs` instead of placing two aggregations side by side")
            canon_aggs, est = ck.aggs(raw_aggs, "aggs", 1, window["seconds"])
            if est > limits.max_total_buckets:
                _fail(CODE_LIMIT, f"the aggregation could produce about {est} buckets (maximum {limits.max_total_buckets})")
            out["aggs"] = canon_aggs

        # size / sort / source
        size = body.get("size")
        ranked = False
        if has_aggs:
            if size is None:
                out["size"] = 0
                ck.applied.append("size defaulted to 0 for an aggregation query (buckets only)")
            elif size != 0 or isinstance(size, bool):
                _fail(CODE_LIMIT, "an aggregation query must use size 0 (rows and buckets are separate queries)")
            else:
                out["size"] = 0
            if "sort" in body:
                _fail(CODE_BAD_CLAUSE, "`sort` is not used by aggregation queries")
        else:
            if size is None:
                default_size = limits.analysis_anchor_limit if atype == ANALYSIS_CONTEXT_WINDOW \
                    else limits.default_hits_size
                out["size"] = default_size
                ck.applied.append(f"size defaulted to {default_size}"
                                  + (" (events to expand for the context window)"
                                     if atype == ANALYSIS_CONTEXT_WINDOW else ""))
            else:
                if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= limits.max_hits_size:
                    _fail(CODE_LIMIT, f"size must be an integer from 0 to {limits.max_hits_size} for a query "
                                      f"without aggregations (0 = count only)")
                out["size"] = size
            count_only = out["size"] == 0
            score_sort = [{"_score": "desc"}, {pc.entry.time_field: "desc"}]
            newest = body.get("sort") in ([{pc.entry.time_field: "desc"}], [{pc.entry.time_field: {"order": "desc"}}])
            ranked = (not count_only and limits.rank_text_matches
                      and ("sort" not in body or newest or body["sort"] == score_sort)
                      and bool(next(_positive_text(out["query"]), None)))
            if newest and ranked:
                out["sort"] = score_sort
                ck.applied.append("replaced the default newest-first sort with relevance ranking")
            elif "sort" in body:
                if count_only:
                    _fail(CODE_BAD_CLAUSE, "`sort` is not used by a count-only query (size 0)")
                out["sort"] = _check_sort(body["sort"], ck, score_sort if ranked else None, generated=generated)
            elif ranked:
                out["sort"] = score_sort
                ck.applied.append("sorted best matches first, ties newest first")
            elif not count_only:
                out["sort"] = [{pc.entry.time_field: {"order": "desc"}}]
                ck.applied.append(f"sorted newest first by {pc.entry.time_field}")

        if (ranked or out["size"] == 0) and _text_context(out["query"], scoring=ranked):
            ck.applied.append("moved required text to must for relevance scoring" if ranked
                              else "moved required text to filter for a count or aggregation")

        allowed_src = set(pc.entry.output_projection)
        if "_source" in body:
            src = body["_source"]
            if not isinstance(src, list) or not all(isinstance(s, str) for s in src) or not src:
                _fail(CODE_PROJECTION, "`_source` must be a non-empty list of field paths")
            bad = [s for s in src if s not in allowed_src]
            if bad:
                _fail(CODE_PROJECTION, f"`_source` fields not returnable for {pid!r}: {bad}. "
                                       f"Returnable: {sorted(allowed_src)}")
            out["_source"] = src
        elif not has_aggs and out["size"] != 0:
            out["_source"] = list(pc.entry.output_projection)
            ck.applied.append("rows limited to the family's output projection")

        if "track_total_hits" in body:
            t = body["track_total_hits"]
            if not (isinstance(t, bool) or (isinstance(t, int) and 1 <= t <= limits.max_track_total_hits)):
                _fail(CODE_BAD_VALUE, "track_total_hits must be true/false or a bounded integer")
            if t is False and not has_aggs and out["size"] == 0:
                _fail(CODE_BAD_VALUE, "a count-only query (size 0, no aggregations) cannot set track_total_hits "
                                      "to false: the count is the answer. Use true for an exact count.")
            out["track_total_hits"] = t

        if "timeout" in body:
            m = _TIMEOUT_RE.match(str(body["timeout"]))
            if not m or int(m.group(1)) * _WINDOW_UNITS[m.group(2)] > limits.search_timeout_seconds:
                _fail(CODE_LIMIT, f"timeout must be at most {limits.search_timeout}")
            out["timeout"] = body["timeout"]
        else:
            out["timeout"] = limits.search_timeout
            ck.applied.append(f"server-side timeout {limits.search_timeout} added (an expired timeout is reported as a partial result)")

        if "from" in body and body["from"] not in (0,):
            _fail(CODE_LIMIT, "paging is not allowed")
        if "from" in body:
            ck.applied.append("removed redundant from: 0")

        if len(json.dumps(out)) > limits.max_query_chars:
            if _expand_text and ck.clauses > input_clauses:
                return check_entry(entry, ctx, now=now, followup_of=followup_of,
                                   generated=generated, _expand_text=False)
            _fail(CODE_LIMIT, f"the canonical query is larger than {limits.max_query_chars} characters")

        analysis = _check_analysis(atype, entry.get("analysis"), ck, out, window) if atype else None
        search_index = None
        if ck.active_at is not None:
            search_index = pc.entry.interval_search_index(time_utils.resolve_time(window["start"]))

        return GuardResult(
            ok=True, query=out, index=pc.entry.index_pattern, pattern_id=pid,
            applied=tuple(dict.fromkeys(ck.applied)), warnings=tuple(dict.fromkeys(ck.warnings)),
            window=window, estimated_buckets=est, approximate_aggregations=tuple(ck.approx),
            intent=intent, analysis=analysis, text_search=_search_summary(out["query"], ck.text_thresholds, ranked),
            explicit_minimum=ck.explicit_minimum,
            search_index=search_index,
        )
    except GuardError as e:
        return GuardResult(ok=False, code=e.code, reason=e.reason, user_message=e.user_message, pattern_id=pid if isinstance(pid, str) else None)


def _check_sort(sort: Any, ck: _Checker, score_sort: list | None, *, generated: bool) -> list:
    items = _items(sort)
    if any(isinstance(item, dict) and "_score" in item for item in items):
        if generated:
            _fail(CODE_GENERATED_SCORE_SORT, "`_score` sort is reserved for guard-applied relevance ranking")
        if score_sort is not None and sort == score_sort:
            return sort
        _fail(CODE_BAD_CLAUSE, "`_score` is only available in the guard's relevance sort for text rows")
    if not items or len(items) > 3:
        _fail(CODE_BAD_CLAUSE, "sort needs 1-3 entries")
    out = []
    for i, it in enumerate(items):
        if not isinstance(it, dict) or len(it) != 1:
            _fail(CODE_BAD_CLAUSE, f"sort[{i}]: expected {{field: 'asc'|'desc'}}")
        (path, spec), = it.items()
        # A text field without a confirmed keyword sub-field has no 'sort' op, so
        # ck.info rejects it with an explanation. With one, its 'sort' op maps to
        # that sub-field: an analysed text field cannot be sorted by OpenSearch, so
        # the sub-field is substituted (exactly as _exact does for term/terms/prefix)
        # and RECORDED. Idempotent: the sub-field's own 'sort' op maps to itself.
        info = ck.info(path, OP_SORT, f"sort[{i}]")
        if any(p == t or p.startswith(t + ".") for p in (path, ck.base_path(path))
               for t in ck.entry.role_paths("text")):
            _fail(CODE_BAD_CLAUSE, f"sort[{i}]: free-text fields cannot be used for sorting")
        order = spec.get("order") if isinstance(spec, dict) else spec
        if order not in ("asc", "desc") or (isinstance(spec, dict) and set(spec) != {"order"}):
            _fail(CODE_BAD_CLAUSE, f"sort[{i}]: order must be 'asc' or 'desc'")
        eff = info.ops[OP_SORT]
        if eff != path:
            ck.info(eff, OP_SORT, f"sort[{i}]")
            ck.applied.append(f"sort[{i}]: sort on analysed text field {path!r} applied to its confirmed keyword "
                              f"sub-field {eff!r}")
        out.append({eff: spec})
    if not isinstance(sort, list):
        ck.applied.append("normalised sort to a list")
    return out


# ---- optional `intent` / `analysis` keys ------------------------------------------------------------------------
#
# Validation only. The algorithms that run an analysis live in analysis.py and are
# driven by the executor; every query they build is checked by check_entry() again.

_ANALYSIS_KEYS = {
    ANALYSIS_ABSENCE: frozenset({"type", "recent_window"}),
    ANALYSIS_CONTEXT_WINDOW: frozenset({"type", "before", "after", "context_filter"}),
    ANALYSIS_INGEST_LAG: frozenset({"type"}),
    ANALYSIS_TEXT_RATIO_SHORTFALL: frozenset({"type"}),
    ANALYSIS_RECURRENCE: frozenset({"type"}),
}


def _intent_and_type(entry: dict, pc: PatternContext) -> tuple[str | None, str | None]:
    """Reads the optional keys. Returns (intent, analysis type or None)."""
    intent = entry.get("intent")
    if intent is not None and (not isinstance(intent, str) or intent not in INTENTS):
        _fail(CODE_INTENT, f"`intent` {intent!r} is not one of {sorted(INTENTS)}; omit `intent` if unsure")
    raw = entry.get("analysis")
    if raw is None:
        if intent in ANALYSIS_TYPES:
            _fail(CODE_ANALYSIS, f"`intent` {intent!r} needs an `analysis` object, at least "
                                 f"{{\"type\": \"{intent}\"}}; nothing is assumed for you")
        return intent, None
    if not isinstance(raw, dict):
        _fail(CODE_ANALYSIS, "`analysis` must be an object such as {\"type\": \"absence\"}")
    atype = raw.get("type")
    if atype not in ANALYSIS_TYPES:
        _fail(CODE_ANALYSIS, f"analysis.type {atype!r} is not one of {sorted(ANALYSIS_TYPES)}")
    if intent is not None and intent != atype:
        _fail(CODE_ANALYSIS, f"`intent` {intent!r} contradicts analysis.type {atype!r}; they must be equal "
                             f"(or omit `intent`)")
    if pc.entry.analysis(atype) is None:
        configured = ", ".join(sorted(pc.entry.analyses)) or "none"
        _fail(CODE_ANALYSIS, f"the {atype!r} analysis is not available for {pc.entry.pattern_id!r} "
                             f"(available: {configured}); answer the question as unmapped instead")
    return intent, atype


def _has_time_range(node: Any, time_field: str) -> bool:
    if isinstance(node, dict):
        r = node.get("range")
        if isinstance(r, dict) and time_field in r:
            return True
        return any(_has_time_range(v, time_field) for v in node.values())
    if isinstance(node, list):
        return any(_has_time_range(v, time_field) for v in node)
    return False


def _role_group_paths(ck: _Checker, role: str, atype: str) -> set[str]:
    """The effective (exact-match) group-by paths of a registry role, as the live
    catalog confirms them. Empty -> the analysis cannot run."""
    paths = {ck.view.group_by_fields[p] for p in ck.entry.role_paths(role) if p in ck.view.group_by_fields}
    if not paths:
        _fail(CODE_ANALYSIS, f"{atype}: the {role!r} field of {ck.entry.pattern_id!r} is not confirmed groupable in "
                             f"the live mapping, so this analysis cannot run")
    return paths


def _single_terms_agg(out: dict, atype: str, what: str) -> tuple[str, dict]:
    aggs = out.get("aggs")
    if not isinstance(aggs, dict) or len(aggs) != 1:
        _fail(CODE_ANALYSIS, f"{atype}: the query must be size 0 with exactly one `terms` aggregation on {what}")
    (name, spec), = aggs.items()
    if "terms" not in spec:
        _fail(CODE_ANALYSIS, f"{atype}: the top-level aggregation must be `terms` on {what}")
    return name, spec


def _parse_param_duration(params: dict, key: str, atype: str) -> int:
    try:
        return parse_short_duration_seconds(params[key])
    except ValueError as e:
        _fail(CODE_ANALYSIS, f"{atype}: `{key}` {e}")


def _check_analysis(atype: str, raw: dict, ck: _Checker, out: dict, window: dict) -> dict:
    """Checks the model-written analysis parameters against the registry and limits.
    Returns the canonical parameters (documented defaults filled in when a key is
    ABSENT, recorded in ck.applied). Never changes a value that was written."""
    params = dict(raw)
    extra = set(params) - _ANALYSIS_KEYS[atype]
    if extra:
        _fail(CODE_ANALYSIS, f"{atype}: unknown parameter(s) {sorted(extra)}; allowed: {sorted(_ANALYSIS_KEYS[atype])}")
    cfg = ck.entry.analysis(atype)
    tf = ck.entry.time_field
    lim = ck.limits

    if atype == ANALYSIS_ABSENCE:
        what = f"the {cfg['entity_role']!r} field"
        _, spec = _single_terms_agg(out, atype, what)
        if "aggs" in spec:
            _fail(CODE_ANALYSIS, f"{atype}: the terms aggregation must not have sub-aggregations")
        allowed = _role_group_paths(ck, cfg["entity_role"], atype)
        if spec["terms"].get("field") not in allowed:
            _fail(CODE_ANALYSIS, f"{atype}: the terms aggregation must group by {what}: {sorted(allowed)}")
        beat = cfg["heartbeat_interval_seconds"]
        if "recent_window" not in params:
            default = _duration_text(beat * cfg["dead_after_intervals"])
            params["recent_window"] = default
            ck.applied.append(f"analysis.recent_window defaulted to {default} (registry: heartbeat every {beat}s, "
                              f"missing after {cfg['dead_after_intervals']} missed; verified={cfg['verified']})")
        recent = _parse_param_duration(params, "recent_window", atype)
        if recent < beat:
            _fail(CODE_ANALYSIS, f"{atype}: `recent_window` {params['recent_window']!r} is shorter than one heartbeat "
                                 f"interval ({beat}s), so every entity would look missing; it has not been changed")
        if recent >= window["seconds"]:
            _fail(CODE_ANALYSIS, f"{atype}: `recent_window` {params['recent_window']!r} must be shorter than the query's "
                                 f"time window ({_duration_text(window['seconds'])}), which is the baseline")

    elif atype == ANALYSIS_CONTEXT_WINDOW:
        if "aggs" in out:
            _fail(CODE_ANALYSIS, f"{atype}: the query finds the event(s) to look around, so it must be a rows query "
                                 f"without aggregations")
        if not 1 <= out["size"] <= lim.analysis_anchor_limit:
            _fail(CODE_ANALYSIS, f"{atype}: at most {lim.analysis_anchor_limit} events are expanded; set `size` "
                                 f"between 1 and {lim.analysis_anchor_limit} (it has not been changed)")
        cap = lim.analysis_context_max_minutes * 60
        for side in ("before", "after"):
            if side not in params:
                params[side] = cfg[f"default_{side}"]
                ck.applied.append(f"analysis.{side} defaulted to {params[side]} (registry default; "
                                  f"verified={cfg['verified']})")
            seconds = _parse_param_duration(params, side, atype)
            if seconds > cap:
                _fail(CODE_ANALYSIS, f"{atype}: `{side}` {params[side]!r} is longer than the maximum of "
                                     f"{lim.analysis_context_max_minutes}m; it has not been shortened",
                      f"The span you asked for around the event ({params[side]}) is longer than the "
                      f"{lim.analysis_context_max_minutes}-minute maximum. Please ask for "
                      f"{lim.analysis_context_max_minutes} minutes or less.")
        src = out.get("_source")
        if isinstance(src, list) and tf not in src:
            _fail(CODE_ANALYSIS, f"{atype}: `_source` must include the time field {tf!r} (it is not added for you)")
        cf = params.get("context_filter")
        if cf is None:
            role = cfg["entity_role"]
            exact = [p for p in ck.entry.role_paths(role)
                     if p in ck.view.allowed_fields and OP_TERM in ck.view.allowed_fields[p].ops]
            if not exact:
                _fail(CODE_ANALYSIS, f"{atype}: without a `context_filter` the window is scoped to the same "
                                     f"{role!r}, but that field supports no exact match in the live mapping")
            if isinstance(src, list) and not set(exact) & set(src):
                _fail(CODE_ANALYSIS, f"{atype}: `_source` must include the {role!r} field {exact} so each event's "
                                     f"value can scope its window (it is not added for you)")
        else:
            if _has_time_range(cf, tf):
                _fail(CODE_ANALYSIS, f"{atype}: `context_filter` must not contain a time range; the window around "
                                     f"each event is added by the system")
            sub = _Checker(ck.pc, lim, ck.now)
            params["context_filter"] = sub.clause(cf, "analysis.context_filter", 2)
            if sub.time_ranges:
                _fail(CODE_ANALYSIS, f"{atype}: `context_filter` must not contain a time range")
            ck.applied.extend(f"analysis.context_filter: {a}" for a in sub.applied)
            ck.warnings.extend(sub.warnings)

    elif atype in (ANALYSIS_INGEST_LAG, ANALYSIS_TEXT_RATIO_SHORTFALL):
        if "aggs" in out or out["size"] == 0:
            _fail(CODE_ANALYSIS, f"{atype}: this analysis reads returned rows, so it needs a rows query "
                                 f"(no aggregations, size 1-{lim.max_hits_size})")
        src = out.get("_source") or []
        if atype == ANALYSIS_INGEST_LAG:
            missing = [f for f in (tf, *cfg["event_time_fields"]) if f not in src]
            if missing:
                _fail(CODE_ANALYSIS, f"{atype}: `_source` must include {missing} to measure the lag (they are not "
                                     f"added for you)")
        else:
            text_paths = [p for p in ck.entry.role_paths(cfg["text_role"]) if p in ck.view.allowed_fields]
            if not text_paths:
                _fail(CODE_ANALYSIS, f"{atype}: the {cfg['text_role']!r} field is not in the live mapping")
            if not set(text_paths) & set(src):
                _fail(CODE_ANALYSIS, f"{atype}: `_source` must include the message field {text_paths} (it is not "
                                     f"added for you)")

    elif atype == ANALYSIS_RECURRENCE:
        what = f"the {cfg['entity_role']!r} field"
        _, spec = _single_terms_agg(out, atype, what)
        allowed = _role_group_paths(ck, cfg["entity_role"], atype)
        if spec["terms"].get("field") not in allowed:
            _fail(CODE_ANALYSIS, f"{atype}: the terms aggregation must group by {what}: {sorted(allowed)}")
        subs = spec.get("aggs") or {}
        hist = next(iter(subs.values()), {}).get("date_histogram") if len(subs) == 1 else None
        if not isinstance(hist, dict):
            _fail(CODE_ANALYSIS, f"{atype}: the terms aggregation needs exactly one sub-aggregation, a "
                                 f"`date_histogram` on {tf!r}, to count separate intervals")
        if hist.get("fixed_interval") != cfg["interval"]:
            _fail(CODE_ANALYSIS, f"{atype}: the date_histogram interval must be {cfg['interval']!r}, the registry's "
                                 f"definition of a separate occurrence (got {hist.get('fixed_interval')!r})")
    return params
