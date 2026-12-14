#!/usr/bin/env python3
"""Trace questions through the live agent, phase by phase, and grade them.

For every lookup (intent) in the agent's answer it records:
  1_router_plan          what the Router decided: ask, source, subfile, dependencies
  2_generator_output     the query the Generator wrote, with query type, time range, metric
  3_validator_verdict    accepted / declined / unmapped / ambiguous (inferred from status;
                         Validator internals are not exposed by the API)
  4_executor_from_agent  the execution block the agent returned (rows, buckets, series, metadata)
  5_direct_replay        the SAME generated query sent straight to OpenSearch / Prometheus,
                         with the exact request and the raw backend response
  6_comparison           agent result vs the direct result

Router and Generator raw LLM text is not exposed by the API, so it is not captured here.
On screen, null fields are hidden; the saved JSON file keeps every field.

Standard library only. Examples:
  python scripts/trace_correlation.py --all                 # run EX-01..EX-08, grade, summary table
  python scripts/trace_correlation.py --ids EX-01,EX-04     # a chosen few
  python scripts/trace_correlation.py --id EX-01 --verbose  # one question, every phase in full
  python scripts/trace_correlation.py --ids EX-02,EX-05 --repeat 5   # pass rate over 5 runs each
  python scripts/trace_correlation.py --question "..."      # free text, not graded
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

_CASE_PATH = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "trace_correlation_cases.json"
_CASES = json.loads(_CASE_PATH.read_text(encoding="utf-8"))
PRESETS = _CASES["presets"]
BAD_PORT = _CASES["nonexistent_port"]

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_EXPR = re.compile(r"^(?P<base>now|\d{4}-\d\d-\d\dT[\d:.]+Z)(?P<off>[+-]\d+[smhd])?$")
_BIG_KEYS = {"hits", "buckets", "points", "series", "values", "result"}


# ----------------------------------------------------------------------------- http
def http(method: str, url: str, body=None, headers=None, timeout: float = 150.0) -> dict:
    data = None if body is None else json.dumps(body).encode("utf-8")
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    t0 = time.perf_counter()
    status, raw, error = None, "", None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        error = repr(exc)
    parsed = None
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
    return {"http_status": status, "elapsed_seconds": round(time.perf_counter() - t0, 3),
            "raw_text": raw, "json": parsed, "error": error}


# ----------------------------------------------------------------------------- time
def parse_expr(expr, now: datetime):
    m = _EXPR.match(str(expr).strip())
    if not m:
        return None
    base = now if m["base"] == "now" else datetime.fromisoformat(m["base"].replace("Z", "+00:00"))
    off = m["off"]
    if off:
        base += timedelta(seconds=int(off[:-1]) * _UNITS[off[-1]])
    return base.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def replace_strings(obj, mapping: dict):
    if isinstance(obj, dict):
        return {k: replace_strings(v, mapping) for k, v in obj.items()}
    if isinstance(obj, list):
        return [replace_strings(v, mapping) for v in obj]
    if isinstance(obj, str) and obj in mapping:
        return mapping[obj]
    return obj


def load_index_map(repo: Path) -> dict:
    path = repo / "app" / "opensearch_catalog" / "index_registry.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {p["domain_reference"]: p["index_pattern"] for p in data.get("patterns", [])}
    except Exception:
        return {}


# ----------------------------------------------------------------------------- replay
def replay_opensearch(entry: dict, os_url: str, index_map: dict, timeout: float) -> dict:
    execution = entry.get("execution") or {}
    index = entry.get("index") or execution.get("index") or index_map.get(entry.get("reference_used"))
    query = entry.get("query")
    if not isinstance(query, dict) or not index:
        return {"skipped": True, "reason": "no query body or index could be determined", "index": index}
    body = query
    rtr = execution.get("resolved_time_range") or {}
    mapping = {}
    if rtr.get("from_expression") and rtr.get("start") and rtr["from_expression"].startswith("now"):
        mapping[rtr["from_expression"]] = rtr["start"]
    if rtr.get("to_expression") and rtr.get("end") and rtr["to_expression"].startswith("now"):
        mapping[rtr["to_expression"]] = rtr["end"]
    if mapping:
        body = replace_strings(body, mapping)
    url = f"{os_url.rstrip('/')}/{urllib.parse.quote(index, safe='*,-_.')}/_search"
    out = http("POST", url, body, timeout=timeout)
    return {"skipped": False,
            "request": {"method": "POST", "url": url, "body": body,
                        "relative_times_replaced_with": mapping or None},
            "http_status": out["http_status"], "elapsed_seconds": out["elapsed_seconds"],
            "error": out["error"], "response": out["json"] if out["json"] is not None else out["raw_text"]}


def replay_prometheus(entry: dict, prom_url: str, timeout: float) -> dict:
    query = entry.get("query")
    if not isinstance(query, str) or not query.strip():
        return {"skipped": True, "reason": "no PromQL string"}
    execution = entry.get("execution") or {}
    rtr = execution.get("resolved_time_range") or {}
    tr = entry.get("time_range") or {}
    now = datetime.now(timezone.utc)
    qtype = (entry.get("query_type") or "instant").lower()
    base = prom_url.rstrip("/")
    if qtype == "range":
        start = rtr.get("start") or rtr.get("from")
        end = rtr.get("end") or rtr.get("to")
        start_dt = parse_expr(start, now) if start else parse_expr(tr.get("from", ""), now)
        end_dt = parse_expr(end, now) if end else parse_expr(tr.get("to", ""), now)
        step = tr.get("step") or (f"{rtr['step_seconds']}s" if rtr.get("step_seconds") else "15s")
        if not (start_dt and end_dt):
            return {"skipped": True, "reason": f"could not resolve range from {tr or rtr}"}
        params = {"query": query, "start": iso(start_dt), "end": iso(end_dt), "step": step}
        url = f"{base}/api/v1/query_range?{urllib.parse.urlencode(params)}"
    else:
        inst = rtr.get("instant") or tr.get("instant")
        inst_dt = parse_expr(inst, now) if isinstance(inst, str) else None
        params = {"query": query}
        if inst_dt:
            params["time"] = f"{inst_dt.timestamp():.3f}"   # keep milliseconds: same instant as the agent
        url = f"{base}/api/v1/query?{urllib.parse.urlencode(params)}"
    out = http("GET", url, timeout=timeout)
    return {"skipped": False, "request": {"method": "GET", "url": url, "params": params},
            "http_status": out["http_status"], "elapsed_seconds": out["elapsed_seconds"],
            "error": out["error"], "response": out["json"] if out["json"] is not None else out["raw_text"]}


# ----------------------------------------------------------------------------- compare
def _floats(values) -> list:
    out = []
    for v in values:
        try:
            out.append(float(v))
        except (TypeError, ValueError):
            pass
    return sorted(out)


def _close(a: list, b: list) -> bool:
    return len(a) == len(b) and all(math.isclose(x, y, rel_tol=1e-9, abs_tol=1e-12) for x, y in zip(a, b))


def compare_opensearch(execution: dict, replay: dict) -> dict:
    resp = replay.get("response") if isinstance(replay.get("response"), dict) else {}
    d_total = ((resp.get("hits") or {}).get("total") or {}).get("value")
    a_total = ((execution.get("metadata") or {}).get("count") or {}).get("value")
    if a_total is None:
        a_total = execution.get("hit_count")
    checks, notes = {}, []
    if d_total is not None and a_total is not None:
        checks["total_hits"] = (a_total == d_total)
    else:
        notes.append("total hits not available on one side")
    d_aggs = {k: v.get("buckets") for k, v in (resp.get("aggregations") or {}).items()
              if isinstance(v, dict) and "buckets" in v}
    a_buckets = execution.get("buckets")
    if a_buckets is not None and d_aggs:
        first = next(iter(d_aggs.values()))
        norm = lambda bs: [(b.get("key"), b.get("doc_count")) for b in (bs or []) if isinstance(b, dict)]
        checks["buckets"] = norm(a_buckets) == norm(first)
    if execution.get("hits") is not None:
        d_rows = len((resp.get("hits") or {}).get("hits") or [])
        notes.append(f"agent rows={len(execution['hits'])}, direct rows={d_rows} "
                     "(agent may group duplicate documents by identity, so equality is not required)")
    return {"match": all(checks.values()) if checks else None, "checks": checks, "notes": notes,
            "agent_total_hits": a_total, "direct_total_hits": d_total}


def compare_prometheus(execution: dict, replay: dict) -> dict:
    resp = replay.get("response") if isinstance(replay.get("response"), dict) else {}
    results = ((resp.get("data") or {}).get("result")) or []
    d_vals = []
    for r in results:
        for pair in (r.get("values") or ([r["value"]] if "value" in r else [])):
            d_vals.append(pair[1])
    a_series = execution.get("series") or []
    a_vals = [p.get("value") for s in a_series for p in (s.get("points") or [])]
    checks = {"series_count": len(a_series) == len(results),
              "values": _close(_floats(a_vals), _floats(d_vals))}
    return {"match": all(checks.values()), "checks": checks,
            "agent_series": len(a_series), "direct_series": len(results),
            "agent_values": _floats(a_vals)[:20], "direct_values": _floats(d_vals)[:20],
            "note": "numbers compared with a relative tolerance of 1e-9"}


# ----------------------------------------------------------------------------- helpers
def exec_status(e: dict):
    return e.get("execution_status") or (e.get("execution") or {}).get("execution_status")


def ran(e: dict) -> bool:
    return exec_status(e) in ("success", "empty_result")


def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


def find_range(q, field):
    for d in walk(q):
        r = d.get("range")
        if isinstance(r, dict) and isinstance(r.get(field), dict):
            return r[field]
    return None


def find_term(q, field):
    for d in walk(q):
        t = d.get("term")
        if isinstance(t, dict) and field in t:
            v = t[field]
            return v.get("value") if isinstance(v, dict) else v
    return None


def verdict(entry: dict) -> dict:
    status = entry.get("status")
    has_query = bool(entry.get("query"))
    if status in ("ok", "success") and has_query:
        v = "accepted"
    elif status == "declined":
        v = "declined (needs clarification or refused)"
    elif status in ("unmapped", "unsupported_metric", "ambiguous_metric"):
        v = status
    elif has_query:
        v = "query produced, status not ok"
    else:
        v = "no query produced"
    return {"verdict": v, "status": status, "reason": entry.get("reason"),
            "explanation": entry.get("explanation"), "clarification": entry.get("clarification"),
            "candidates": entry.get("candidates"),
            "note": "Validator internals are not exposed by the API; verdict is inferred from status and reason."}


def build_intents(result: dict, a, index_map: dict):
    entries = result.get("results") if result.get("mode") == "multi" and result.get("results") else [result]
    intents, pairs = [], []
    for e in entries:
        ex = e.get("execution") or {}
        source = (e.get("data_source") or "").lower()
        phases = {
            "1_router_plan": {k: e.get(k) for k in
                              ("intent_id", "ask", "data_source", "reference_used", "pattern_id", "depends_on")},
            "2_generator_output": {"query": e.get("query"), "query_type": e.get("query_type"),
                                   "time_range": e.get("time_range"),
                                   "measurement_used": e.get("measurement_used"), "index": e.get("index")},
            "3_validator_verdict": verdict(e),
            "4_executor_from_agent": {"executed": ran(e), "execution_status": exec_status(e), "execution": ex},
        }
        if not ran(e):
            replay = {"skipped": True, "reason": "the agent did not execute this lookup"}
            cmp_ = None
        elif e.get("query") and source == "opensearch":
            replay = replay_opensearch(e, a.os_url, index_map, a.timeout)
            if e.get("analysis") and not replay.get("skipped"):
                cmp_ = {"match": None, "reason": "the direct replay covers only the first query of this analysis"}
            else:
                cmp_ = compare_opensearch(ex, replay) if not replay.get("skipped") else None
        elif e.get("query") and source == "prometheus":
            replay = replay_prometheus(e, a.prom_url, a.timeout)
            cmp_ = compare_prometheus(ex, replay) if not replay.get("skipped") else None
        else:
            replay = {"skipped": True, "reason": "no executable query for this lookup"}
            cmp_ = None
        phases["5_direct_replay"] = replay
        phases["6_comparison"] = cmp_ if cmp_ is not None else {"match": None, "reason": "nothing to compare"}
        intents.append({"intent_id": e.get("intent_id") or "single", "phases": phases})
        pairs.append((e, cmp_))
    return intents, pairs


# ----------------------------------------------------------------------------- grading
def c(name, ok, detail=""):
    return {"check": name, "ok": bool(ok), "detail": detail if not isinstance(detail, (dict, list)) else json.dumps(detail)[:160]}


def agrees(pairs):
    return all((cm or {}).get("match") for e, cm in pairs if ran(e))


def grade(test_id: str, pairs: list, a) -> tuple[list, list]:
    out, warns = [], []
    for e, _ in pairs:
        if e.get("depends_on") and e.get("status") == "unsupported_metric" and not ran(e):
            warns.append(f"{e.get('intent_id')}: skipped dependent is labelled 'unsupported_metric' "
                         "(should say it was not run because its parent returned nothing)")
    T, port, node = a.time, a.port, a.node
    es = [p[0] for p in pairs]
    if test_id == "EX-01":
        out.append(c("3 lookups", len(es) == 3, len(es)))
        if len(es) != 3:
            return out, warns
        e1, e2, e3 = es
        refs = [x.get("reference_used", "") or "" for x in es]
        out.append(c("reference files match the three planned lookups",
                     [r.rsplit("/", 1)[-1] for r in refs] == [_CASES["references"][key] for key in ("event", "jobs", "metric")], refs))
        out.append(c("all three executed", all(ran(x) for x in es), [exec_status(x) for x in es]))
        r1 = find_range(e1.get("query"), _CASES["event_time_field"])
        out.append(c("event: gte == lte == T", r1 and r1.get("gte") == T and r1.get("lte") == T, r1))
        q1 = e1.get("query")
        out.append(c("event: full port and exact event terms",
                     find_term(q1, _CASES["port_field"]) == port
                     and all(find_term(q1, field) == value for field, value in _CASES["exact_event_terms"].items())))
        q2 = e2.get("query")
        out.append(c("jobs: depends on the event lookup", e1.get("intent_id") in (e2.get("depends_on") or []), e2.get("depends_on")))
        out.append(c("jobs: linked location matches the expected node", find_term(q2, _CASES["job_node_field"]) == node, find_term(q2, _CASES["job_node_field"])))
        s, en = find_range(q2, "start_time"), find_range(q2, "end_time")
        out.append(c("jobs: start_time <= T and end_time > T",
                     s and en and s.get("lte") == T and en.get("gt") == T, [s, en]))
        q3 = e3.get("query") or ""
        out.append(c("congestion: range query", e3.get("query_type") == "range", e3.get("query_type")))
        out.append(c("congestion: location == port and > 75",
                     f'location="{port}"' in q3 and re.search(r">\s*75\b", q3) is not None, q3))
        rtr = (e3.get("execution") or {}).get("resolved_time_range") or {}
        t_dt = parse_expr(T, datetime.now(timezone.utc))
        want = (iso(t_dt - timedelta(minutes=5)), iso(t_dt)) if t_dt else (None, None)
        out.append(c("congestion: window is T-5m .. T", (rtr.get("start"), rtr.get("end")) == want, rtr))
        out.append(c("agent result == direct result", agrees(pairs)))
    elif test_id == "EX-02":
        out.append(c("asks for an exact time", any(e.get("status") == "declined"
                     and e.get("reason") == "parameter_requires_clarification" and e.get("clarification") for e in es)))
        out.append(c("nothing executed", not any(ran(e) for e in es),
                     [exec_status(e) for e in es]))
        q = json.dumps([e.get("query") for e in es])
        invented = sorted(set(re.findall(r"\d{4}-\d\d-\d\dT[\d:]+Z", q)))
        out.append(c("no invented date in any query", not invented, invented))
    elif test_id == "EX-03":
        e1 = es[0]
        out.append(c("event lookup executed and empty", exec_status(e1) == "empty_result", exec_status(e1)))
        out.append(c("full port kept intact", find_term(e1.get("query"), _CASES["port_field"]) == BAD_PORT, find_term(e1.get("query"), _CASES["port_field"])))
        out.append(c("later lookups did not run", not any(ran(e) for e in es[1:]), [exec_status(e) for e in es[1:]]))
        out.append(c("agent result == direct result", agrees(pairs)))
    elif test_id == "EX-04":
        e = es[0]
        out.append(c("status ok, prometheus", e.get("status") == "ok" and e.get("data_source") == "prometheus", e.get("status")))
        out.append(c("subfile node-exporter/cpu.md", (e.get("reference_used") or "").endswith("node-exporter/cpu.md"), e.get("reference_used")))
        out.append(c("instant query on node_cpu_seconds_total", e.get("query_type") == "instant" and "node_cpu_seconds_total" in str(e.get("query")), e.get("query")))
        out.append(c("executed and agent == direct", ran(e) and agrees(pairs)))
    elif test_id == "EX-05":
        statuses = [e.get("status") for e in es]
        asks_for_choice = any(e.get("clarification") and (
            e.get("status") == "ambiguous_metric" or (
                e.get("status") == "declined" and e.get("reason") == "parameter_requires_clarification"
            )
        ) for e in es)
        out.append(c("asks which memory measurement or scope the user means", asks_for_choice, statuses))
        out.append(c("no query, nothing executed", not any(
            e.get("query") or e.get("executed") or exec_status(e) not in (None, "not_executed") for e in es
        )))
        candidates = [e.get("candidates") for e in es if e.get("status") == "ambiguous_metric"]
        out.append(c("ambiguous_metric lists at least 2 candidates",
                     all(isinstance(choices, list) and len(choices) >= 2 for choices in candidates)))
    elif test_id == "EX-06":
        e = es[0]
        out.append(c("status unmapped", e.get("status") == "unmapped", e.get("status")))
        out.append(c("no query, nothing executed", not e.get("query") and not ran(e)))
    elif test_id == "EX-07":
        e = es[0]
        q = e.get("query")
        out.append(c("status ok, fabric-health.md", e.get("status") == "ok" and (e.get("reference_used") or "").endswith("fabric-health.md"), e.get("reference_used")))
        out.append(c("excludes HEALTHY on PhysicalSubContext",
                     "HEALTHY" in json.dumps(q) and "must_not" in json.dumps(q) and "PhysicalSubContext" in json.dumps(q)))
        aggs = (q or {}).get("aggs") or {}
        out.append(c("terms aggregation by switch", any("Switch" in json.dumps(v) for v in aggs.values()), list(aggs)))
        out.append(c("executed and agent == direct", ran(e) and agrees(pairs)))
    elif test_id == "EX-08":
        e = es[0]
        q = e.get("query")
        out.append(c("status ok, job reference", e.get("status") == "ok" and (e.get("reference_used") or "").endswith(_CASES["references"]["jobs"]), e.get("reference_used")))
        s, en = find_range(q, "start_time"), find_range(q, "end_time")
        out.append(c("job node and active-at interval",
                     find_term(q, _CASES["job_node_field"]) == node and s and en and s.get("lte") == T and en.get("gt") == T, [s, en]))
        out.append(c("executed and agent == direct", ran(e) and agrees(pairs)))
    return out, warns


# ----------------------------------------------------------------------------- display
def drop_nulls(o):
    if isinstance(o, dict):
        return {k: drop_nulls(v) for k, v in o.items() if v is not None and v != {}}
    if isinstance(o, list):
        return [drop_nulls(v) for v in o]
    return o


def shrink(o, n: int, key=None):
    if isinstance(o, dict):
        return {k: shrink(v, n, k) for k, v in o.items()}
    if isinstance(o, list):
        if key in _BIG_KEYS and len(o) > n:
            return [shrink(v, n, key) for v in o[:n]] + [f"... {len(o) - n} more (full list is in the saved file)"]
        return [shrink(v, n, key) for v in o]
    return o


def compact_json(o) -> str:
    return json.dumps(o, separators=(",", ":"), default=str)


def result_preview(ex: dict, rows: int) -> list:
    lines = []
    if ex.get("hits"):
        for h in ex["hits"][:rows]:
            lines.append("row    " + compact_json(h.get("fields", h) if isinstance(h, dict) else h))
        if len(ex["hits"]) > rows:
            lines.append(f"row    ... {len(ex['hits']) - rows} more")
    if ex.get("buckets"):
        for b in ex["buckets"][:rows]:
            lines.append("bucket " + compact_json(b))
    for s in (ex.get("series") or [])[:3]:
        pts = s.get("points") or []
        labels = {k: v for k, v in (s.get("labels") or {}).items() if k != "__name__"}
        vals = ", ".join(str(p.get("value")) for p in pts[:rows])
        lines.append(f"series {compact_json(labels)} points={len(pts)} values: {vals}{' ...' if len(pts) > rows else ''}")
    return lines


def print_compact(record: dict, pairs: list, rows: int) -> None:
    print("=" * 88)
    print(f"{record['test_id']}  {record['question']}")
    print(f"HTTP {record['http_status']}  {record['mode']}  status={record['application_status']}  {record['elapsed_seconds']}s")
    for e, cm in pairs:
        tag = e.get("intent_id") or "single"
        ex = e.get("execution") or {}
        m = (e.get("measurement_used") or {}).get("name")
        print("-" * 88)
        print(f"[{tag}] {e.get('status')}  source={e.get('data_source')}  subfile={e.get('reference_used')}  "
              f"exec={exec_status(e)}  agent==direct: {(cm or {}).get('match')}")
        if e.get("depends_on"):
            print(f"       depends_on={e['depends_on']}")
        if m:
            print(f"       metric/measure: {m}")
        if e.get("query") is not None:
            print(f"       QUERY {compact_json(e['query'])}")
        if e.get("query_type") or e.get("time_range"):
            print(f"       type={e.get('query_type')} time_range={compact_json(e.get('time_range'))}")
        if e.get("clarification"):
            print(f"       CLARIFY {e['clarification']}")
        if e.get("explanation") and not e.get("query"):
            print(f"       WHY {e['explanation']}")
        for line in result_preview(ex, rows):
            print("       " + line)


def print_verbose(record: dict, rows: int) -> None:
    bar = "=" * 88
    print(bar)
    print(f"QUESTION: {record['question']}")
    print(f"HTTP {record['http_status']}  mode={record['mode']}  status={record['application_status']}  elapsed={record['elapsed_seconds']}s")
    print("PHASE 0  request sent to the agent:")
    print(json.dumps(record["agent_request"], indent=2))
    for it in record["intents"]:
        print(bar)
        print(f"INTENT {it['intent_id']}")
        for name, body in it["phases"].items():
            print("-" * 88)
            print(f"PHASE {name}")
            print(json.dumps(shrink(drop_nulls(body), rows), indent=2, default=str))
    print(bar)


# ----------------------------------------------------------------------------- run
def read_env_key(env_file):
    if os.environ.get("API_KEY"):
        return os.environ["API_KEY"]
    if env_file and Path(env_file).exists():
        for line in Path(env_file).read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


_RUN_COUNTER = [0]


def run_one(test_id: str, question: str, a, headers: dict, index_map: dict, out_dir: Path):
    url = f"{a.agent_url.rstrip('/')}/api/v1/query"
    body = {"question": question}
    reply = http("POST", url, body, headers=headers, timeout=a.timeout)
    if reply["error"] or not isinstance(reply["json"], dict):
        return None, [], [c("agent call succeeded", False, f"http={reply['http_status']} {reply['error'] or reply['raw_text'][:200]}")], []
    result = reply["json"].get("result") or {}
    intents, pairs = build_intents(result, a, index_map)
    statuses = sorted({str(e.get("status")) for e, _ in pairs})
    record = {
        "test_id": test_id, "question": question, "request_sent": True,
        "agent_request": {"method": "POST", "url": url, "body": body,
                          "headers": {k: ("<redacted>" if k.lower() == "x-api-key" else v) for k, v in headers.items()}},
        "elapsed_seconds": reply["elapsed_seconds"], "http_status": reply["http_status"],
        "mode": result.get("mode"),
        "application_status": result.get("status") or ", ".join(statuses),
        "intents": intents, "raw_response": reply["json"], "raw_response_text": reply["raw_text"],
    }
    checks, warns = grade(test_id, pairs, a) if test_id in PRESETS else ([], [])
    record["grading"] = {"checks": checks, "warnings": warns}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    _RUN_COUNTER[0] += 1
    path = out_dir / f"{test_id}_{stamp}_{_RUN_COUNTER[0]:03d}.json"
    path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
    record["_path"] = str(path)
    return record, pairs, checks, warns


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--all", action="store_true", help="run every preset EX-01..EX-08 and print a summary table")
    p.add_argument("--ids", help="comma separated presets, e.g. EX-01,EX-04")
    p.add_argument("--id", help="one preset id (shown in full detail unless --compact)")
    p.add_argument("--question", "-q", help="free-text question (not graded)")
    p.add_argument("--port", default="x1000c4r1j24p1")
    p.add_argument("--time", default="2026-12-13T13:00:34Z")
    p.add_argument("--node", default="x1000c4s0b0n0")
    p.add_argument("--agent-url", default=os.environ.get("AGENT_URL", "http://127.0.0.1:8101"))
    p.add_argument("--os-url", default=os.environ.get("OPENSEARCH_URL", "http://127.0.0.1:9250"))
    p.add_argument("--prom-url", default=os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090"))
    p.add_argument("--env-file", default=None)
    p.add_argument("--out", default="testlogs/trace")
    p.add_argument("--rows", type=int, default=5)
    p.add_argument("--timeout", type=float, default=150.0)
    p.add_argument("--repeat", type=int, default=1, help="run each selected question N times (measures LLM flakiness)")
    p.add_argument("--verbose", action="store_true", help="print every phase in full (default for a single --id)")
    p.add_argument("--compact", action="store_true", help="short view even for a single --id")
    a = p.parse_args(argv)

    if a.all:
        runs = [(i, PRESETS[i]) for i in PRESETS]
    elif a.ids:
        wanted = [x.strip() for x in a.ids.split(",") if x.strip()]
        bad = [x for x in wanted if x not in PRESETS]
        if bad:
            print(f"Unknown preset(s): {', '.join(bad)}. Known: {', '.join(PRESETS)}")
            return 2
        runs = [(i, PRESETS[i]) for i in wanted]
    elif a.id:
        if a.id not in PRESETS:
            print(f"Unknown preset {a.id}. Known: {', '.join(PRESETS)}")
            return 2
        runs = [(a.id, PRESETS[a.id])]
    elif a.question:
        runs = [("ADHOC", a.question)]
    else:
        p.error("give --all, --ids, --id or --question")
        return 2

    runs = runs * max(1, a.repeat) if a.repeat > 1 and not a.all else (runs * a.repeat if a.repeat > 1 else runs)
    headers = {}
    key = read_env_key(a.env_file)
    if key:
        headers["X-API-Key"] = key
    repo = Path(__file__).resolve().parent.parent
    index_map = load_index_map(repo)
    out_dir = Path(a.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    single = len(runs) == 1
    show_verbose = a.verbose or (single and not a.compact)

    summary = []
    for test_id, template in runs:
        question = template.format(port=a.port, time=a.time, node=a.node)
        print(f"... running {test_id}", flush=True)
        record, pairs, checks, warns = run_one(test_id, question, a, headers, index_map, out_dir)
        if record is None:
            print(f"{test_id}: {checks[0]['detail']}")
            summary.append({"id": test_id, "verdict": "ERROR", "failed": [checks[0]["detail"]], "warnings": [], "file": None})
            continue
        if show_verbose:
            print_verbose(record, a.rows)
        else:
            print_compact(record, pairs, a.rows)
        if checks:
            print("-" * 88)
            for ck in checks:
                print(f"   [{'PASS' if ck['ok'] else 'FAIL'}] {ck['check']}" + ("" if ck["ok"] else f"   -> {ck['detail']}"))
            for w in warns:
                print(f"   [WARN] {w}")
        print(f"   saved: {record['_path']}")
        failed = [ck["check"] for ck in checks if not ck["ok"]]
        verdict_ = "n/a" if not checks else ("PASS" if not failed else "FAIL")
        summary.append({"id": test_id, "verdict": verdict_, "failed": failed, "warnings": warns, "file": record["_path"]})

    if len(summary) > 1 or summary and summary[0]["verdict"] != "n/a":
        print("\n" + "=" * 88)
        print("SUMMARY")
        print("=" * 88)
        for s in summary:
            print(f"{s['id']:<7} {s['verdict']:<6} {'; '.join(s['failed'])}")
            for w in s["warnings"]:
                print(f"{'':<14}WARN {w}")
        if a.repeat > 1:
            print("-" * 88)
            print(f"PASS RATE over {a.repeat} runs each")
            seen = []
            for s_ in summary:
                if s_["id"] in seen:
                    continue
                seen.append(s_["id"])
                group = [x for x in summary if x["id"] == s_["id"]]
                ok_n = sum(1 for x in group if x["verdict"] == "PASS")
                fails = {}
                for x in group:
                    for f_ in x["failed"]:
                        fails[f_] = fails.get(f_, 0) + 1
                extra = "  failing checks: " + "; ".join(f"{k} x{v}" for k, v in fails.items()) if fails else ""
                print(f"{s_['id']:<7} {ok_n}/{len(group)} passed{extra}")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        sp = out_dir / f"summary_{stamp}.json"
        sp.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"\nsummary saved: {sp}")
    return 0 if all(s["verdict"] in ("PASS", "n/a") for s in summary) else 1


if __name__ == "__main__":
    sys.exit(main())
