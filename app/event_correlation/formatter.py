"""Structured evidence output and the user-facing text for a `CorrelationResult`.

`result_to_dict` is the single source of truth; `format_result` renders text from that same
(already redacted) dict, so the two can never disagree.

Redaction (decision D12): every string in the evidence output goes through the existing
`redact_value` with the port's `RedactionPolicy`, EXCEPT `generated_queries`. Those are shown exactly as
generated/executed (a redacted query would misstate what was run); they contain only registered field
names, identifiers taken from the request/event/fixture, and timestamps, never document free text.
Rows are already projected to the registered fields upstream and no raw documents are emitted.
"""
from __future__ import annotations

import json
from typing import Any

from app.event_correlation.correlate import AFFECTED_LABEL
from app.event_correlation.models import CorrelationResult, CorrelationStatus
from app.event_correlation.rules import ELEVATED_THRESHOLD, METRIC_NAME
from app.opensearch_catalog.redaction import RedactionPolicy, RedactionStats, redact_value

_LABEL_WIDTH = 19
_SUMMARY_LABELS_HIDDEN = {"__name__", "location", "switch", "port"}


def _num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else repr(v)


def result_to_dict(result: CorrelationResult, policy: RedactionPolicy | None = None) -> dict:
    """The structured result. Findings are present only for COMPLETED; otherwise they are empty and
    `findings_presented` is false."""
    policy = policy or RedactionPolicy()
    completed = result.status == CorrelationStatus.COMPLETED.value
    d: dict[str, Any] = {
        "status": result.status,
        "findings_presented": completed,
        "message": result.message,
        "dataset": result.dataset.as_dict(),
        "event": None if result.event is None else result.event.as_dict(),
        "event_selection": None if result.selection is None else result.selection.as_dict(),
        "event_exclusions": [{"reason": r, "source_id": i} for r, i in result.event_exclusions],
        "topology": None if result.topology is None else result.topology.as_dict(),
        "jobs": [{**j.as_dict(), "assessment_label": AFFECTED_LABEL} for j in result.jobs],
        "job_exclusions": [{"identity": {"server_name": x.identity[0], "job_id": x.identity[1]},
                            "geoname": x.geoname, "reason": x.reason, "source_id": x.source_id,
                            "time_comparison": x.comparison.as_dict()} for x in result.job_exclusions],
        "metric": {"name": METRIC_NAME, "elevated_rule": f"value > {ELEVATED_THRESHOLD}",
                   "timestamp_basis": result.metric_basis, "sampling": dict(result.metric_sampling or {}),
                   "series": [s.as_dict() for s in result.metric_series],
                   "exclusions": [x.as_dict() for x in result.metric_exclusions]},
        "assessment": None if result.assessment is None else {"code": result.assessment_code,
                                                              "text": result.assessment},
        "failure": None if result.failure is None else result.failure.as_dict(),
        "stages": [s.as_dict() for s in result.stages],
        "executions": list(result.executions),
        "assumptions": list(result.assumptions),
        "limitations": list(result.limitations),
    }
    queries = list(result.generated_queries)          # exact, not redacted (see module docstring)
    stats = RedactionStats()
    d = redact_value(d, policy, stats)
    d["generated_queries"] = queries
    d["redaction"] = stats.to_dict(policy)
    return d


# ---- text -----------------------------------------------------------------------------


def _kv(label: str, value: str) -> str:
    return f"{label + ':':<{_LABEL_WIDTH}}{value}"


def _series_suffix(labels: dict, many: bool) -> str:
    shown = {k: v for k, v in labels.items() if k != "__name__"} if many else \
        {k: v for k, v in labels.items() if k not in _SUMMARY_LABELS_HIDDEN}
    return "" if not shown else " [" + ", ".join(f"{k}={v}" for k, v in sorted(shown.items())) + "]"


def _cmp(c: dict) -> str:
    lo = ("<=" if c["lower_inclusive"] else "<")
    hi = ("<=" if c["upper_inclusive"] else "<")
    return (f"{c['lower']} {lo} {c['instant']} {hi} {c['upper']} -> "
            f"{'satisfied' if c['satisfied'] else 'NOT satisfied'}")


def _span(times: list[str]) -> str:
    return times[0] if len(times) == 1 else f"{times[0]} through {times[-1]} ({len(times)} points)"


def _coverage_phrase(sampling: dict) -> str:
    step = f"step {sampling.get('step_seconds')}s"
    cov = sampling.get("coverage")
    if cov == "step_not_coarser_than_scrape_interval":
        return f"{step}, not coarser than the {sampling.get('scrape_interval_seconds')}s scrape interval"
    if cov == "samples_may_be_skipped":
        return f"{step}; observed samples were spaced closer than the step"
    return f"{step}; scrape interval not confirmed"


def _metric_lines(d: dict) -> list[str]:
    series = d["metric"]["series"]
    sampling = d["metric"]["sampling"]
    if not series:
        word = "elevated sample" if sampling.get("coverage") == "step_not_coarser_than_scrape_interval" \
            else f"value > {ELEVATED_THRESHOLD}"
        return [_kv("Metric evidence", f"no {word} found at the evaluated points ({_coverage_phrase(sampling)})")]
    lines = []
    for s in series:
        suffix = _series_suffix(dict(s["labels"]), len(series) > 1)
        for smp in s["samples"]:
            if smp["timestamp_basis"] == "sample_time":
                lines.append(_kv("Metric evidence", f"value {_num(smp['value'])} at {smp['timestamp']} on the same port"
                                 + suffix))
            else:   # evaluation time only: never worded as a raw sample inside the window
                lines.append(_kv("Metric evidence", f"elevated value {_num(smp['value'])} returned at evaluation time "
                                 f"{_span(smp['evaluation_times'])} (source sample time not established) on the "
                                 "same port" + suffix))
    return lines


def _summary(d: dict) -> list[str]:
    ev = d["event"]
    mapping = (d["topology"] or {}).get("mapping")
    lines = [_kv("Event", f"{ev['PortState']} at {ev['EventTimestamp']}"),
             _kv("Switch / port", f"{ev['Switch']} / {ev['Port']}"),
             _kv("Neighbor", ev["Neighbor"]),
             _kv("Mapped node", f"{mapping['node_geoname']} ({mapping['slurm_node']})")]
    if not d["jobs"]:
        lines.append(_kv("Overlapping job", "none"))
    for j in d["jobs"]:
        job = j["job"]
        outcome = ", ".join(p for p in (job["job_state"], f"exit code {job['exit_code']}" if job["exit_code"] else None)
                            if p) or "not reported"
        lines += [_kv("Overlapping job", f"{j['identity']['server_name']} / {j['identity']['job_id']}"),
                  _kv("Job interval", f"{job['start_time']} to {job['end_time']}"),
                  _kv("Job outcome", outcome)]
    lines += _metric_lines(d)
    lines.append(_kv("Assessment", d["assessment"]["text"]))
    return lines


def _query_line(q: dict) -> str:
    flag = "executed" if q["executed"] else "NOT executed (generated only)"
    if q["data_source"] == "prometheus":
        tr = q["time_range"]
        return (f"  [{flag}] {q['stage']} (prometheus, range {tr['start']} to {tr['end']}, step {tr['step_seconds']}s): "
                f"{q['query']}")
    return (f"  [{flag}] {q['stage']} (opensearch, index {q['index']}): "
            f"{json.dumps(q['query'], separators=(',', ':'))}")


def _details(d: dict) -> list[str]:
    out: list[str] = []
    ev = d["event"]
    if ev:
        out += ["", "Source records"]
        src = ev["source"]
        out.append(f"  Event document: index={src['index']} id={src['id']}")
        dups = (d["event_selection"] or {}).get("duplicate_documents", [])
        if dups:
            out.append("  Duplicate event documents: " + ", ".join(f"{x['source']['index']}/{x['source']['id']}" for x in dups))
        for j in d["jobs"]:
            docs = ", ".join(f"{s['index']}/{s['id']} (geoname {s['geoname']})" for s in j["source"])
            name = f" (job_name: {j['job']['job_name']})" if j["job"]["job_name"] else ""
            out.append(f"  Job {j['identity']['server_name']} / {j['identity']['job_id']}{name}: "
                       f"{j['duplicate_documents']} document(s): {docs}")
    topo = d["topology"]
    if topo:
        out += ["", "Mapping evidence"]
        m = topo["mapping"]
        out.append(f"  Neighbor {topo['neighbor']} in cluster {topo['cluster']} at {topo['event_time']}: {topo['status']}")
        if m:
            out.append(f"  -> node_geoname {m['node_geoname']}, slurm_node {m['slurm_node']}, slurm_server "
                       f"{m['slurm_server']} (valid {m['valid_from']} to {m['valid_until']})")
        for c in topo["comparisons"]:
            out.append(f"  validity of mapping to {c['mapping']['node_geoname']}: {_cmp(c['comparison'])}")
        out.append(f"  mapping rows ignored because they belong to another cluster: {topo['excluded_other_cluster']}")
        if topo["status"] != "resolved":
            out.append(f"  {topo['message']}")
    if d["findings_presented"]:
        sampling = d["metric"]["sampling"]
        if sampling:
            rec = sampling["recovery"]
            out += ["", "Metric sampling"]
            out.append("  timestamp basis: " + (
                "source sample time (recovered with a timestamp() companion query)" if sampling["timestamp_basis"] == "sample_time"
                else f"evaluation time only (source sample time not recovered: {rec['reason']})"))
            out.append(f"  evaluation step: {sampling['step_seconds']}s; scrape interval: "
                       + (f"{sampling['scrape_interval_seconds']}s (supplied by the caller)"
                          if sampling["scrape_interval_seconds"] else "not confirmed"))
            out.append(f"  coverage: {sampling['coverage']}")
            sp = sampling.get("observed_sample_spacing")
            if sp:
                gap = (f", spaced {sp['min_gap_seconds']}s to {sp['max_gap_seconds']}s apart"
                       if sp["min_gap_seconds"] is not None else "")
                out.append(f"  observed samples: {sp['distinct_samples']} distinct in {sp['series']} series{gap} "
                           "(an observation, not a verified scrape interval)")
        out += ["", "Time comparisons"]
        for j in d["jobs"]:
            out.append(f"  Job {j['identity']['server_name']} / {j['identity']['job_id']}, "
                       f"{j['time_comparison']['rule']}: {_cmp(j['time_comparison'])}")
        for s in d["metric"]["series"]:
            for smp in s["samples"]:
                if smp["timestamp_basis"] == "sample_time":
                    what = (f"Metric source sample {_num(smp['value'])} at {smp['timestamp']} (series {dict(s['labels'])}), "
                            f"returned at evaluation time {_span(smp['evaluation_times'])}")
                else:
                    what = (f"Metric evaluation point {_num(smp['value'])} at {_span(smp['evaluation_times'])} "
                            f"(series {dict(s['labels'])}; source sample time not established)")
                out.append(f"  {what}: {smp['time_comparison']['rule']}: {_cmp(smp['time_comparison'])}")
        exc_j, exc_m = d["job_exclusions"], d["metric"]["exclusions"]
        if exc_j or exc_m:
            out.append(f"  Excluded by the Python re-check: {len(exc_j)} job document(s), {len(exc_m)} metric point(s)/series")
            for x in exc_j:
                out.append(f"    job {x['identity']['server_name']} / {x['identity']['job_id']}: {x['reason']}")
            for x in exc_m:
                basis = {"sample_time": "source sample", "evaluation_time": "evaluation time"}.get(x["timestamp_basis"], "series")
                seen = f" (returned at evaluation time {_span(x['evaluation_times'])})" if x["evaluation_times"] else ""
                out.append(f"    metric {dict(x['labels'])} {basis} {x['timestamp']}: {x['reason']}{seen}")
    out += ["", "Generated queries"] + [_query_line(q) for q in d["generated_queries"]]
    if not d["generated_queries"]:
        out.append("  none was generated")
    out += ["", "Execution status"]
    for s in d["stages"]:
        executed = {True: "source called", False: "source NOT called", None: "no source call"}[s["executed"]]
        out.append(f"  {s['stage']}: {s['outcome']} ({executed})" + (f" - {s['detail']}" if s["detail"] else ""))
    for e in d["executions"]:
        meta = e.get("metadata")
        out.append(f"  {e['stage']}: execution_status={e.get('execution_status')} endpoint={e.get('endpoint', 'n/a')} "
                   f"range={json.dumps(e.get('resolved_time_range'), separators=(',', ':'))} "
                   f"fetched_at={e.get('fetched_at', 'n/a')}"
                   + (f" metadata={json.dumps(meta, separators=(',', ':'), default=str)}" if meta else ""))
    out += ["", "Assumptions"] + [f"  - {a}" for a in d["assumptions"]]
    out += ["", "Limitations"] + [f"  - {x}" for x in d["limitations"]]
    return out


def format_result(result: CorrelationResult, policy: RedactionPolicy | None = None) -> str:
    """The user-facing text. For COMPLETED it starts with the document's expected-output block; for every
    other status it states the outcome and why no correlation findings are presented."""
    d = result_to_dict(result, policy)
    if d["findings_presented"]:
        head = _summary(d)
    else:
        head = [d["message"]]
        if d["failure"]:
            f = d["failure"]
            head.append(_kv("Failed stage", f"{f['stage']} ({f['code']})"))
            head.append(_kv("Reason", f["message"]))
        ev = d["event"]
        if ev:
            head.append(_kv("Selected event", f"{ev['PortState']} at {ev['EventTimestamp']} on {ev['Switch']} / "
                                              f"{ev['Port']} (neighbor {ev['Neighbor']})"))
        if d["status"] == CorrelationStatus.STAGE_FAILED.value:
            head.append("Findings from stages that completed are withheld; a partial correlation is not presented.")
    return "\n".join(head + _details(d)) + "\n"
