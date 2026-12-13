"""Project normalized parent evidence for one routed lookup."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from app import query_provenance, time_utils
from app.skill_index import SkillIndex


@dataclass
class ParentEvidence:
    prompt: str = ""
    filters: list[tuple[str, str, object]] = field(default_factory=list)
    problem: str | None = None
    candidates: list[dict] | None = None


def links_between(links, source: str, target: str) -> tuple[query_provenance.SourceLink, ...]:
    return tuple(link for link in links if link.source.reference == source and link.target.reference == target)


def _is_utc_time(value) -> bool:
    try:
        return time_utils.parse_fixed_time(value) is not None
    except time_utils.TimeParseError:
        return False


def linked_parent(parent_id: str, parent: dict, links: tuple[query_provenance.SourceLink, ...],
                  skill: SkillIndex) -> ParentEvidence:
    execution = parent.get("execution") or {}
    if execution.get("execution_status") == "empty_result":
        return ParentEvidence(problem=f"Earlier lookup {parent_id!r} found no matching evidence.")
    if execution.get("execution_status") != "success" or (execution.get("metadata") or {}).get("partial"):
        return ParentEvidence(problem=f"Earlier lookup {parent_id!r} did not return a complete result.")

    is_rows = "hits" in execution
    observed = execution.get("hits" if is_rows else "series") or []
    if not observed:
        return ParentEvidence(problem=f"Earlier lookup {parent_id!r} found no matching rows or series.")
    key = "fields" if is_rows else "labels"
    rows_meta = (execution.get("metadata") or {}).get("rows") or {}
    more_rows = rows_meta.get("more_available") if is_rows else False
    if is_rows and more_rows is None:
        limit = (parent.get("query") or {}).get("size")
        more_rows = isinstance(limit, int) and len(observed) >= limit
    if len(observed) > 1 or execution.get("truncated") or more_rows:
        candidates = []
        for row in observed[:5]:
            timestamp = row.get("timestamp") or (row.get("points") or [{}])[-1].get("timestamp")
            candidates.append({"timestamp": timestamp, key: row.get(key) or {}})
        return ParentEvidence(problem=f"Which candidate from earlier lookup {parent_id!r} should be used?",
                              candidates=candidates)
    if not links:
        return ParentEvidence(problem=f"Earlier lookup {parent_id!r} has no declared link to this reference.")

    row = observed[0]
    values = row.get(key) or {}
    times = {name: value for name, value in values.items() if _is_utc_time(value)}
    timestamp = row.get("timestamp") or (row.get("points") or [{}])[-1].get("timestamp")
    if timestamp is not None:
        times.setdefault("timestamp", timestamp)
    filters = []
    given = {}
    for link in links:
        if link.source.kind != ("field" if is_rows else "label"):
            return ParentEvidence(problem=f"Earlier lookup {parent_id!r} returned the wrong evidence shape for this link.")
        value = values.get(link.source.name)
        if not query_provenance._scalar(value) or not query_provenance._scalar(transformed := link.apply(value)):
            return ParentEvidence(problem=f"Earlier lookup {parent_id!r} did not return a usable {link.source.name!r}.")
        given[link.source.name] = value
        filters.append((link.target.kind, link.target.name, transformed))

    notes = []
    for link in links:
        text = skill.read_reference(link.target.reference)
        section = text.partition("\n## Linking from other sources\n")[2].split("\n## ", 1)[0]
        notes.extend(block for block in section.strip().split("\n\n") if f"`{link.id}`" in block)
    return ParentEvidence(
        prompt=f"Executed parent {parent_id!r}: {json.dumps({'linked_values': given, 'times': times}, ensure_ascii=False)}\n"
               f"Required exact filters (kind, field or label, value): {json.dumps(filters, ensure_ascii=False)}\n"
               + "\n".join(dict.fromkeys(notes)),
        filters=filters,
    )
