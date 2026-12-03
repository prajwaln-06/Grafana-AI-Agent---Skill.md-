"""Run the source-sample contract against a real, backfilled Prometheus binary."""
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.config import Settings
from app.event_correlation import SlingshotEvent
from app.event_correlation import metric_query as mq
from app.event_correlation.timeutil import parse_utc
from tests.event_correlation_fixtures import DS, EVENT

PROM_DIR = Path(os.environ.get("PROMETHEUS_DIR") or ".")
EXE = ".exe" if os.name == "nt" else ""
PROMTOOL = PROM_DIR / f"promtool{EXE}"
PROMETHEUS = PROM_DIR / f"prometheus{EXE}"
pytestmark = pytest.mark.skipif(not (PROMTOOL.is_file() and PROMETHEUS.is_file()),
                                reason="set PROMETHEUS_DIR to an unpacked Prometheus release")

M = mq.METRIC_NAME
LOC = 'location="x1000c1r3j100p0",switch="x1000c1r3",port="j100p0"'
EV = SlingshotEvent.from_source(EVENT, DS)


def epoch(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp())


def openmetrics() -> str:
    g0 = [("2026-07-21T18:09:00Z", 100), ("2026-07-21T18:14:00Z", 100)]            # sparse; 18:09 is BEFORE the window
    g1 = [(epoch("2026-07-21T18:08:00Z") + i * 15, 100 if epoch("2026-07-21T18:08:00Z") + i * 15 == epoch("2026-07-21T18:12:15Z") else 10)
          for i in range(0, 8 * 60 // 15 + 1)]                                    # 15 s scrape, ONE sample at 100
    lines = [f"# TYPE {M} gauge"]
    lines += [f'{M}{{{LOC},group="0"}} {v} {epoch(t)}' for t, v in g0]
    lines += [f'{M}{{{LOC},group="1"}} {v} {t}' for t, v in g1]
    for stamp, value in (
        ("2026-07-21T18:09:59.999Z", 101), ("2026-07-21T18:10:00Z", 102),
        ("2026-07-21T18:13:01.100Z", 100), ("2026-07-21T18:13:01.800Z", 10),
        ("2026-07-21T18:15:00Z", 103), ("2026-07-21T18:15:00.001Z", 104),
    ):
        lines.append(f'{M}{{{LOC},group="boundaries"}} {value} {parse_utc(stamp).timestamp():.3f}')
    return "\n".join(lines + ["# EOF"]) + "\n"


@pytest.fixture(scope="module")
def prom(tmp_path_factory):
    root = Path(tmp_path_factory.mktemp("prom"))
    (root / "data.om").write_text(openmetrics(), newline="\n")
    subprocess.run([str(PROMTOOL.resolve()), "tsdb", "create-blocks-from", "openmetrics", str(root / "data.om"),
                    str(root / "blocks")], check=True, capture_output=True)
    db = root / "db"
    shutil.copytree(root / "blocks", db)
    (root / "prom.yml").write_text("global:\n  scrape_interval: 15s\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([str(PROMETHEUS.resolve()), f"--config.file={root / 'prom.yml'}", f"--storage.tsdb.path={db}",
                             f"--web.listen-address=127.0.0.1:{port}", "--storage.tsdb.retention.time=3000d"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(url + "/-/ready", timeout=1)
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        else:
            pytest.fail("prometheus did not become ready")
        yield mq.PrometheusClientPort(Settings(prometheus_url=url, prometheus_timeout_seconds=10.0))
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def by_group(r):
    return {dict(s.labels)["group"]: [e.sample.timestamp for e in s.evidence] for s in r.series}


def test_pre_window_sample_is_excluded_and_in_window_sample_is_reported_once(prom):
    result = mq.fetch_metric(prom, DS, EV)
    assert result.ok and result.sampling["timestamp_basis"] == "sample_time"
    assert by_group(result)["0"] == [parse_utc("2026-07-21T18:14:00Z")]


def test_short_spikes_between_evaluations_are_returned_from_storage(prom):
    result = mq.fetch_metric(prom, DS, EV)
    assert by_group(result)["1"] == [parse_utc("2026-07-21T18:12:15Z")]
    series = next(s for s in result.series if dict(s.labels)["group"] == "boundaries")
    assert [(e.sample.timestamp, e.sample.value) for e in series.evidence if e.sample.value == 100] == [
        (parse_utc("2026-07-21T18:13:01.100Z"), 100)
    ]


def test_prometheus_range_vector_includes_both_required_bounds_only(prom):
    result = mq.fetch_metric(prom, DS, EV)
    assert by_group(result)["boundaries"] == [parse_utc(value) for value in (
        "2026-07-21T18:10:00Z", "2026-07-21T18:13:01.100Z", "2026-07-21T18:15:00Z")]
    early = [x for x in result.exclusions if dict(x.labels)["group"] == "boundaries"]
    assert [(x.timestamp, x.reason) for x in early] == [
        (parse_utc("2026-07-21T18:09:59.999Z"), "outside_window")]
    fractional = SlingshotEvent.from_source({**EVENT, "EventTimestamp": "2026-07-21T18:15:00.000001Z"}, DS)
    result = mq.fetch_metric(prom, DS, fractional)
    assert by_group(result)["boundaries"] == [parse_utc(value) for value in (
        "2026-07-21T18:13:01.100Z", "2026-07-21T18:15:00Z")]
