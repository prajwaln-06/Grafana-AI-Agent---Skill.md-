"""Validate identifying literals in a dependent read against its evidence."""
from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from app import time_utils
from app.opensearch_catalog.redaction import IP_PLACEHOLDER, USER_PLACEHOLDER


class ProvenanceError(ValueError):
    """A source-link declaration or query literal could not be verified."""


@dataclass(frozen=True)
class LinkField:
    reference: str
    kind: str
    name: str


@dataclass(frozen=True)
class SourceLink:
    id: str
    source: LinkField
    target: LinkField
    transform: str
    pattern: re.Pattern[str] | None = None

    def apply(self, value):
        if self.transform == "identity":
            return value
        if not isinstance(value, str):
            return None
        if self.transform == "lowercase":
            return value.lower()
        if self.transform == "uppercase":
            return value.upper()
        return self.pattern.sub("", value, count=1)


def _link_field(raw, skills_root: Path) -> LinkField:
    if not isinstance(raw, dict) or set(raw) not in ({"reference", "field"}, {"reference", "label"}):
        raise ProvenanceError("Each link endpoint needs a reference and exactly one field or label.")
    kind = "field" if "field" in raw else "label"
    reference, name = raw["reference"], raw[kind]
    if not all(isinstance(value, str) and value.strip() for value in (reference, name)):
        raise ProvenanceError("Link reference and field names must be nonempty strings.")
    path = PurePosixPath(reference)
    if (path.parts[:1] != ("references",) or ".." in path.parts or "\\" in reference
            or path.suffix != ".md" or not (skills_root / path).is_file()):
        raise ProvenanceError("A source link must point to a Markdown file under skills/references.")
    return LinkField(reference, kind, name)


def load_source_links(skills_root: Path) -> tuple[SourceLink, ...]:
    path = skills_root / "references" / "source-links.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()
    except (OSError, ValueError) as exc:
        raise ProvenanceError("Could not read the source links.") from exc
    if not isinstance(rows, list):
        raise ProvenanceError("Source links must be an array.")

    links = []
    ids = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "from", "to", "transform"}:
            raise ProvenanceError("Each source link needs id, from, to, and transform.")
        link_id, transform = row["id"], row["transform"]
        if not isinstance(link_id, str) or not link_id.strip() or link_id in ids:
            raise ProvenanceError("Source link IDs must be nonempty and unique.")
        ids.add(link_id)
        if not isinstance(transform, dict) or not isinstance(transform.get("type"), str):
            raise ProvenanceError("Each source link needs a transform type.")
        kind = transform["type"]
        pattern = None
        if kind in ("strip_suffix_regex", "strip_prefix_regex"):
            expression = transform.get("pattern")
            if set(transform) != {"type", "pattern"} or not isinstance(expression, str) or not expression:
                raise ProvenanceError("A strip transform needs a nonempty regex pattern.")
            try:
                # Constrain the operation even for a registry pattern with no explicit anchor.
                pattern = re.compile(f"(?:{expression})\\Z" if kind == "strip_suffix_regex" else f"\\A(?:{expression})")
            except re.error as exc:
                raise ProvenanceError("A source link has an invalid regex pattern.") from exc
        elif kind not in ("identity", "lowercase", "uppercase") or set(transform) != {"type"}:
            raise ProvenanceError("A source link uses an unsupported transform.")
        links.append(SourceLink(link_id, _link_field(row["from"], skills_root),
                                _link_field(row["to"], skills_root), kind, pattern))
    return tuple(links)


@dataclass(frozen=True)
class Literal:
    name: str
    value: object
    kind: str
    required_filter: bool = False


def _opensearch_literals(node, required=True):
    if isinstance(node, list):
        for child in node:
            yield from _opensearch_literals(child, required)
    elif isinstance(node, dict):
        for key, child in node.items():
            if key in ("term", "terms") and isinstance(child, dict):
                for name, value in child.items():
                    values = value if key == "terms" else [value.get("value") if isinstance(value, dict) else value]
                    if isinstance(values, list):
                        for item in values:
                            yield Literal(name.removesuffix(".keyword"), item, "field", required and len(values) == 1)
            elif key == "range" and isinstance(child, dict):
                for name, bounds in child.items():
                    if isinstance(bounds, dict):
                        for value in bounds.values():
                            if isinstance(value, str):
                                yield Literal(name, value, "time")
            else:
                yield from _opensearch_literals(child, required and key in ("query", "bool", "filter", "must"))


_PROMQL_TOKENS = re.compile(
    r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`[^`]*`|\#[^\r\n]*|=~|!~|!=|[{}@,=]|'''
    r'''[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|[a-zA-Z_][a-zA-Z0-9_:.]*|[^\s]''',
    re.DOTALL,
)
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")


def _prometheus_tokens(query: str) -> list[str]:
    return [m[0] for m in _PROMQL_TOKENS.finditer(query) if not m[0].startswith("#")]


def has_fixed_promql_time(query: str) -> bool:
    tokens = _prometheus_tokens(query)
    return any(token == "@" and _NUMBER.fullmatch(value) for token, value in zip(tokens, tokens[1:]))


def _prometheus_literals(query: str):
    tokens = _prometheus_tokens(query)
    inside = False
    for i, token in enumerate(tokens):
        if token in ("{", "}"):
            inside = token == "{"
        elif token == "@" and not inside:
            value = tokens[i + 1] if i + 1 < len(tokens) else ""
            if _NUMBER.fullmatch(value):
                yield Literal("PromQL @", value, "time")
            elif value not in ("start", "end") or tokens[i + 2:i + 4] != ["(", ")"]:
                raise ProvenanceError("A PromQL @ modifier has no verifiable time literal.")
        elif inside and token in ("=", "!=", "=~", "!~"):
            if i == 0 or i + 1 == len(tokens) or not tokens[i + 1].startswith(('"', "'", "`")):
                raise ProvenanceError("A label matcher has no verifiable string literal.")
            name, quoted = tokens[i - 1], tokens[i + 1]
            try:
                name = ast.literal_eval(name) if name.startswith(('"', "'")) else name.removeprefix("`").removesuffix("`")
                value = quoted[1:-1] if quoted.startswith("`") else ast.literal_eval(quoted)
            except (ValueError, SyntaxError) as exc:
                raise ProvenanceError("A label matcher has an invalid string literal.") from exc
            if token in ("=~", "!~"):
                raise ProvenanceError(f"Use a literal matcher for dependent label {name!r}.")
            yield Literal(name, value, "label", token == "=" and name != "__name__")


def _scalar(value) -> bool:
    return type(value) in (str, bool, int, float) and value != "" and (
        not isinstance(value, str) or not any(mask in value for mask in (IP_PLACEHOLDER, USER_PLACEHOLDER))
    )


def _typed(value):
    return type(value), value


def _mentioned(question: str, value) -> bool:
    text = str(value).lower() if isinstance(value, bool) else str(value)
    return re.search(rf"(?<![\w./-]){re.escape(text)}(?![\w/-]|[.:][\w])", question) is not None


def _relative(expression: str) -> bool:
    if not expression.strip().lower().startswith("now"):
        return False
    try:
        time_utils.resolve_relative_time(expression)
    except (time_utils.TimeParseError, OverflowError):
        return False
    return True


def _scalar_values(value):
    return (item for item in (value if isinstance(value, list) else [value]) if _scalar(item))


def _parent_values(parents, target: str, links: tuple[SourceLink, ...]):
    supplied = set()
    mapped = set()
    for parent in parents:
        execution = parent.get("execution") or {}
        if execution.get("execution_status") != "success":
            continue
        rows = [hit.get("fields") or {} for hit in execution.get("hits", [])]
        series = execution.get("series", [])
        labels = [item.get("labels") or {} for item in series]
        supplied.update(_typed(value) for row in [*rows, *labels] for field in row.values()
                        for value in _scalar_values(field))
        supplied.update(_typed(hit["timestamp"]) for hit in execution.get("hits", []) if _scalar(hit.get("timestamp")))
        supplied.update(_typed(value) for item in series for point in item.get("points", [])
                        for value in (point.get("timestamp"), point.get("value")) if _scalar(value))
        for link in links:
            if link.target.reference != target or link.source.reference != parent.get("reference_used"):
                continue
            fields = rows if link.source.kind == "field" else labels
            for row in fields:
                for value in _scalar_values(row.get(link.source.name)):
                    transformed = link.apply(value)
                    if _scalar(transformed):
                        mapped.add((link.target.kind, link.target.name, _typed(transformed)))
    return supplied, mapped


def validate_parent_time_bounds(entry: dict, question: str, parents=()) -> str | None:
    """Require a lookup's evaluation time to come from supplied or executed evidence."""
    source = (entry.get("data_source") or "").strip().lower()
    if source == "opensearch":
        bounds = [item.value for item in _opensearch_literals(entry.get("query")) if item.kind == "time"]
    elif source == "prometheus":
        time_range = entry.get("time_range")
        time_range = time_range if isinstance(time_range, dict) else {}
        keys = ("time",) if entry.get("query_type") == "instant" else ("from", "to")
        bounds = [time_range.get(key, entry.get(key)) for key in keys]
        if has_fixed_promql_time(entry.get("query") or ""):
            return "Use exact UTC literals in the lookup's bounds; a numeric evaluation-time override is not grounded."
    else:
        bounds = []

    if not bounds:
        return "A lookup that supplies evidence to another lookup requires exact UTC time bounds."
    supplied, _ = _parent_values(parents, entry.get("reference_used"), ())
    for bound in bounds:
        try:
            fixed = time_utils.parse_fixed_time(bound)
        except time_utils.TimeParseError:
            fixed = None
        if fixed is None or fixed.has_offset:
            return "A prerequisite lookup needs literal UTC timestamps; relative times and offsets cannot select it."
        if _typed(fixed.anchor) not in supplied and not _mentioned(question, fixed.anchor):
            return "An exact UTC time bound was absent from the original question and executed parent evidence."
    return None


def validate_dependent_query(entry: dict, question: str, parents: list[dict], links: tuple[SourceLink, ...],
                             *, required_values=(), required_bindings=()) -> str | None:
    """Return the first scope or provenance failure in an otherwise valid read."""
    source, query = (entry.get("data_source") or "").strip().lower(), entry.get("query")
    supplied, mapped = _parent_values(parents, entry.get("reference_used"), links)
    try:
        if source == "opensearch" and isinstance(query, dict):
            literals = list(_opensearch_literals(query))
        elif source == "prometheus" and isinstance(query, str):
            literals = list(_prometheus_literals(query))
            time_range = entry.get("time_range") or {}
            literals.extend(Literal(key, time_range[key], "time") for key in ("time", "from", "to") if key in time_range)
        else:
            return "Dependent query has no verifiable source query."
    except ProvenanceError as exc:
        return str(exc)

    positive = {_typed(item.value) for item in literals if item.required_filter and _scalar(item.value)}
    if any(_typed(value) not in positive for value in required_values):
        return "Dependent query did not retain the resolved entity filter and could run unfiltered."
    bound = {(item.kind, item.name, _typed(item.value)) for item in literals
             if item.required_filter and _scalar(item.value)}
    for kind, name, value in required_bindings:
        if (kind, name, _typed(value)) not in bound:
            return f"Dependent query needs an exact {kind} filter on {name!r} with the linked parent value."
    for item in literals:
        value = item.value
        if not _scalar(value):
            return f"Dependent {item.kind} {item.name!r} has no verifiable literal."
        if item.kind == "time" and isinstance(value, str):
            if _relative(value):
                continue
            try:
                fixed = time_utils.parse_fixed_time(value)
            except time_utils.TimeParseError as exc:
                return f"Dependent time {item.name!r} is invalid: {exc}"
            if fixed is not None:
                value = fixed.anchor
        if (_typed(value) not in supplied and (item.kind, item.name, _typed(value)) not in mapped
                and not _mentioned(question, value)):
            return f"Dependent {item.kind} {item.name!r} has a literal absent from the question and parent evidence."
    return None
