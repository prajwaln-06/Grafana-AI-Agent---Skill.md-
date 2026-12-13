"""Test-only helpers for the event-correlation tests (synthetic documents from the mentor
document's example, plus small mapping responses). Not production data."""
from __future__ import annotations

from app.event_correlation import DatasetContext, TopologyMapping, TopologyResolution, TopologyStatus
from app.event_correlation import service
from app.event_correlation.metric_query import escape_label_value
from app.event_correlation.local_adapter import LocalSearchAdapter
from app.event_correlation.timeutil import parse_utc

PORTSTATE_INDEX = "slingshot_portstate"
JOBS_INDEX_PATTERN = "slurm_jobs-*"
JOBS_INDEX = "slurm_jobs-2026.07.21"
DS = DatasetContext("training-cluster")

EVENT = {"Switch": "x1000c1r3b0", "Port": "x1000c1r3j100p0", "PortType": "edge", "Neighbor": "x1000c1s0b0n1h0",
         "PortState": "LinkDown", "EventTimestamp": "2026-07-21T18:15:00Z", "TimeStamp": "2026-07-21T18:15:00Z",
         "@timestamp": "2026-07-21T18:15:10Z"}
JOB = {"server_name": "training-wlm", "job_id": "38646", "job_name": "network_test",
       "nodes_assigned": ["nid033", "nid034"], "geoname": "x1000c1s0b0n1", "geolocation": "x1000c1s0b0n1",
       "start_time": "2026-07-21T18:11:36Z", "end_time": "2026-07-21T18:21:44Z", "job_state": "COMPLETED",
       "exit_code": "0:0", "@timestamp": "2026-07-21T18:11:40Z"}
MAPPING_ROW = {"cluster": "training-cluster", "neighbor": "x1000c1s0b0n1h0", "node_geoname": "x1000c1s0b0n1",
               "slurm_node": "nid033", "slurm_server": "training-wlm",
               "valid_from": "2026-07-21T00:00:00Z", "valid_until": "2026-07-22T00:00:00Z"}

PORT_KEYWORDS = ("Switch", "Port", "PortType", "Neighbor", "PortState")
JOB_KEYWORDS = ("server_name", "job_id", "job_name", "geoname", "geolocation", "job_state", "exit_code")


def _props(keyword_fields, dates, *, text_with_keyword=(), text_only=()):
    props = {f: {"type": "keyword"} for f in keyword_fields}
    for f in text_with_keyword:
        props[f] = {"type": "text", "fields": {"keyword": {"type": "keyword", "ignore_above": 256}}}
    for f in text_only:
        props[f] = {"type": "text"}
    for f in dates:
        props[f] = {"type": "date"}
    return props


def portstate_mapping(style="keyword"):
    """keyword: plain keyword fields. text_keyword: text + `.keyword`. text_only: no exact-match field."""
    kw = PORT_KEYWORDS
    dates = ("EventTimestamp", "TimeStamp", "@timestamp")
    if style == "keyword":
        props = _props(kw, dates)
    elif style == "text_keyword":
        props = _props((), dates, text_with_keyword=kw)
    elif style == "text_only":
        props = _props((), dates, text_only=kw)
    else:
        raise ValueError(style)
    return {PORTSTATE_INDEX: {"mappings": {"properties": props}}}


def jobs_mapping(style="keyword"):
    kw = JOB_KEYWORDS
    dates = ("start_time", "end_time", "@timestamp")
    if style == "keyword":
        props = _props(kw, dates)
    elif style == "text_keyword":
        props = _props((), dates, text_with_keyword=kw)
    elif style == "text_only":
        props = _props((), dates, text_only=kw)
    else:
        raise ValueError(style)
    props["nodes_assigned"] = {"type": "keyword"}
    return {JOBS_INDEX: {"mappings": {"properties": props}}}


def event(i="e1", **over):
    return (PORTSTATE_INDEX, i, {**EVENT, **over})


def job(i="j1", **over):
    return (JOBS_INDEX, i, {**JOB, **over})


def adapter(docs=(), style="keyword"):
    return LocalSearchAdapter(docs, mappings={"slingshot_portstate": portstate_mapping(style),
                                              "slurm_jobs-*": jobs_mapping(style)})


def mapping_obj(**over):
    return TopologyMapping.from_row({**MAPPING_ROW, **over})


def resolution(mapping=None, status=TopologyStatus.RESOLVED, ds=DS, event_time="2026-07-21T18:15:00Z"):
    m = mapping if mapping is not None else mapping_obj()
    return TopologyResolution(status=status, dataset=ds, neighbor=m.neighbor, event_time=parse_utc(event_time),
                              mapping=m if status is TopologyStatus.RESOLVED else None,
                              valid_mappings=(m,) if status is TopologyStatus.RESOLVED else (), comparisons=(),
                              excluded_other_cluster=0, message="test")


# ---- metric (Prometheus-compatible) fixtures ----------------------------------------

METRIC_NAME = "congestion_rxcongestion_cassini_blockedpercentage"
METRIC_SAMPLE = {"metric": METRIC_NAME, "location": "x1000c1r3j100p0", "switch": "x1000c1r3", "port": "j100p0",
                 "timestamp": "2026-07-21T18:14:00Z", "value": 100}


def metric_sample(**over):
    return {**METRIC_SAMPLE, **over}


def metric_adapter(samples=(), **kw):
    from app.event_correlation.local_metric_adapter import LocalMetricAdapter
    return LocalMetricAdapter(samples, **kw)


def fixture_source_query(stage: str, facts: dict) -> dict:
    """Return a fixture model response for tests of the query pipeline."""
    if stage == "metric_query":
        location = escape_label_value(facts["location"])
        return {"query": f'{facts["metric"]}{{{facts["label"]}="{location}"}}[{facts["selector_window"]}]'}

    fields = facts["fields"]
    filters = [{"term": {fields["exact_match"][key]: value}} for key, value in facts["required_values"].items()]
    dates = fields["range"]
    if stage == "event_query":
        sort = dates["EventTimestamp"]
        filters.insert(0, {"range": {sort: {"gte": facts["window_start"], "lte": facts["window_end"]}}})
    elif stage == "job_query":
        sort = dates["start_time"]
        filters.extend(({"range": {sort: {"lte": facts["event_time"]}}},
                        {"range": {dates["end_time"]: {"gt": facts["event_time"]}}}))
    else:
        raise ValueError(f"Unexpected fixture stage {stage!r}")
    return {"query": {"track_total_hits": True, "size": facts["size"], "_source": facts["projection"],
                      "sort": [{sort: {"order": "asc"}}], "query": {"bool": {"filter": filters}}}}


def fixture_route(intent: service.Intent, *, stages=("event_query", "job_query", "metric_query")) -> dict:
    from app.event_correlation.registry import routing_sources

    sources = routing_sources()
    return {"matched_references": [{"reference_path": service.REFERENCE, "data_source": service.MODE}],
            "correlation_plan": {stage: sources[stage]["reference_path"] for stage in stages},
            service.MODE: {key: getattr(intent, key) for key in ("window_start", "window_end", "port", "switch", "neighbor")}}
