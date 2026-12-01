"""Schema skill: a data dictionary of the documented fields, types and units.

Only fields named in the mentor document appear here; anything else is rejected
rather than guessed. Types are logical types, not OpenSearch mapping types.

`exact_match` is a LOGICAL requirement: the field takes part in an exact
(case-sensitive, whole-value) comparison under a documented correlation rule
(`exact_match_rule` names it). It says nothing about the physical OpenSearch
mapping. Whether a field is queried as `field` or `field.keyword` must be decided
from the real (simulator) mappings later; this dictionary deliberately holds no
such information.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.event_correlation.errors import UnknownFieldError

SLINGSHOT_PORTSTATE = "slingshot_portstate"
SLURM_JOBS = "slurm_jobs-*"
PORT_METRIC = "congestion_rxcongestion_cassini_blockedpercentage"
TOPOLOGY = "topology_fixture"


@dataclass(frozen=True)
class FieldSpec:
    name: str
    type: str
    unit: str | None = None
    note: str | None = None
    exact_match: bool = False
    exact_match_rule: str | None = None


_UTC = "UTC ISO-8601"


def _f(name: str, type_: str, unit: str | None = None, note: str | None = None,
       exact: str | None = None) -> tuple[str, FieldSpec]:
    """`exact` is the correlation rule that requires an exact match on this field, if any."""
    return name, FieldSpec(name, type_, unit, note, exact_match=exact is not None, exact_match_rule=exact)


DATA_DICTIONARY: dict[str, dict[str, FieldSpec]] = {
    SLINGSHOT_PORTSTATE: dict([
        _f("Switch", "string", note="preserved only; not matched (metric `switch` label format differs)"),
        _f("Port", "string", exact="Metric rule: label `location` must equal the event's complete Port"),
        _f("PortType", "string", note="the document's example value for an edge port is 'edge'",
           exact="Rule 1: select edge ports"),
        _f("Neighbor", "string", exact="Rule 2: equals topology `neighbor`"),
        _f("PortState", "string", note="'LinkDown' selects link-down events",
           exact="Rule 1: PortState == \"LinkDown\""),
        _f("EventTimestamp", "timestamp", _UTC, "event time for this exercise"),
        _f("TimeStamp", "timestamp", _UTC), _f("@timestamp", "timestamp", _UTC, "ingest time; not the event time"),
    ]),
    SLURM_JOBS: dict([
        _f("server_name", "string", exact="Rule 3: server_name equals mapped slurm_server; Rule 5 identity"),
        _f("job_id", "string", note="identity is (server_name, job_id)",
           exact="Rule 5: identity comparison for deduplication (not a query filter)"),
        _f("job_name", "string"), _f("nodes_assigned", "string_list"),
        _f("geoname", "string", note="node location", exact="Rule 3: geoname equals mapped node_geoname"), _f("geolocation", "string"),
        _f("start_time", "timestamp", _UTC), _f("end_time", "timestamp", _UTC),
        _f("job_state", "string"), _f("exit_code", "string"), _f("@timestamp", "timestamp", _UTC),
    ]),
    PORT_METRIC: dict([
        _f("location", "label", note="switch port; compared with the event's complete Port",
           exact="Metric rule: location equals the event's Port"),
        _f("switch", "label", note="format differs from the event's Switch; not equated without a verified mapping"),
        _f("port", "label"),
        _f("timestamp", "timestamp", _UTC),
        _f("value", "number", "percent (unconfirmed; the document asks to confirm units)",
           "elevated means value > 75 in this exercise"),
    ]),
    TOPOLOGY: dict([
        _f("cluster", "string", exact="Rule 2: equals the dataset cluster"),
        _f("neighbor", "string", exact="Rule 2: equals the event's Neighbor"),
        _f("node_geoname", "string", exact="Rule 3: matched against job geoname"),
        _f("slurm_node", "string", note="reported as the mapped Slurm node; not matched"),
        _f("slurm_server", "string", exact="Rule 3: matched against job server_name"),
        _f("valid_from", "timestamp", _UTC, "inclusive"), _f("valid_until", "timestamp", _UTC, "exclusive"),
    ]),
}


def sources() -> tuple[str, ...]:
    return tuple(DATA_DICTIONARY)


def fields_for(source: str) -> tuple[FieldSpec, ...]:
    if source not in DATA_DICTIONARY:
        raise UnknownFieldError(f"unknown source {source!r}; known: {list(DATA_DICTIONARY)}")
    return tuple(DATA_DICTIONARY[source].values())


def lookup_field(source: str, field: str) -> FieldSpec:
    """Exact, case-sensitive lookup; raises UnknownFieldError for anything undocumented."""
    specs = {s.name: s for s in fields_for(source)}
    if field not in specs:
        raise UnknownFieldError(f"{field!r} is not a documented field of {source!r}; valid: {sorted(specs)}")
    return specs[field]


def exact_match_fields(source: str) -> tuple[str, ...]:
    return tuple(f.name for f in fields_for(source) if f.exact_match)


def require_known_fields(source: str, fields: list[str] | tuple[str, ...]) -> None:
    for f in fields:
        lookup_field(source, f)
