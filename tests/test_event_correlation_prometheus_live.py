"""Opt-in: the metric stage against a REAL Prometheus server (local, throw-away, backfilled data).

Skipped unless PROMETHEUS_DIR points at an unpacked Prometheus release (containing `prometheus` and
`promtool`). It verifies the two semantics the in-memory adapter only models: lookback carry-forward of an
older sample, and `timestamp(<plain selector>)` returning the SOURCE sample time. It is not a test of the
project's simulator, which is not available.
"""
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

PROM_DIR = os.environ.get("PROMETHEUS_DIR")
pytestmark = pytest.mark.skipif(not PROM_DIR or not (Path(PROM_DIR or ".") / "promtool").exists(),
                                reason="set PROMETHEUS_DIR to an unpacked Prometheus release to run")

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
    return "\n".join(lines + ["# EOF"]) + "\n"


@pytest.fixture(scope="module")
def prom(tmp_path_factory):
    root = Path(tmp_path_factory.mktemp("prom"))
    (root / "data.om").write_text(openmetrics())
    subprocess.run([f"{PROM_DIR}/promtool", "tsdb", "create-blocks-from", "openmetrics", str(root / "data.om"),
                    str(root / "blocks")], check=True, capture_output=True)
    db = root / "db"
    shutil.copytree(root / "blocks", db)
    (root / "prom.yml").write_text("global:\n  scrape_interval: 15s\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([f"{PROM_DIR}/prometheus", f"--config.file={root / 'prom.yml'}", f"--storage.tsdb.path={db}",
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


def test_lookback_carried_sample_is_excluded_and_the_in_window_sample_is_reported_once(prom):
    r = mq.fetch_metric(prom, DS, EV)
    assert r.ok and r.basis == "sample_time" and r.sampling["recovery"]["status"] == "recovered"
    assert by_group(r)["0"] == [parse_utc("2026-07-21T18:14:00Z")]
    carried = [x for x in r.exclusions if dict(x.labels)["group"] == "0"]
    assert [(x.reason, x.timestamp) for x in carried] == [("outside_window", parse_utc("2026-07-21T18:09:00Z"))]
    assert carried[0].evaluation_times[0] == parse_utc("2026-07-21T18:10:00Z")    # Prometheus DID return it at 18:10


def test_a_one_sample_spike_is_found_at_the_default_step_and_missed_at_60s(prom):
    fine = mq.fetch_metric(prom, DS, EV)
    assert by_group(fine)["1"] == [parse_utc("2026-07-21T18:12:15Z")]
    coarse = mq.fetch_metric(prom, DS, EV, step_seconds=60)
    assert "1" not in by_group(coarse) and coarse.sampling["coverage"] == "scrape_interval_unknown"
    exact = mq.fetch_metric(prom, DS, EV, step_seconds=15, scrape_interval_seconds=15)
    assert by_group(exact)["1"] == [parse_utc("2026-07-21T18:12:15Z")] and exact.coverage_confirmed


def test_observed_spacing_matches_the_backfilled_scrape_interval(prom):
    sp = mq.fetch_metric(prom, DS, EV).sampling["observed_sample_spacing"]
    assert sp["series"] == 2 and sp["min_gap_seconds"] == 15.0
