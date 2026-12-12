"""Tests for Prometheus config, 17 alert rules, compose mounts, and monitoring smoke test."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

import httpx
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
PROMETHEUS_CONFIG_PATH = REPO_ROOT / "prometheus" / "prometheus.yml"
ALERT_RULES_PATH = REPO_ROOT / "prometheus" / "alert_rules.yml"
COMPOSE_MAIN_PATH = REPO_ROOT / "docker-compose.yml"
COMPOSE_MON_PATH = REPO_ROOT / "docker-compose.monitoring.yml"
SMOKE_SCRIPT_PATH = REPO_ROOT / "scripts" / "smoke_test_monitoring.py"


def _load_smoke_module():
    spec = importlib.util.spec_from_file_location("smoke_test_monitoring", SMOKE_SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_prometheus_config_merges_existing_jobs_and_agent_scrape():
    cfg = yaml.safe_load(PROMETHEUS_CONFIG_PATH.read_text(encoding="utf-8"))
    assert "alert_rules.yml" in cfg.get("rule_files", [])

    jobs = {job["job_name"]: job for job in cfg["scrape_configs"]}
    for required_existing_job in (
        "prometheus",
        "node-exporter",
        "cadvisor",
        "demo-dataset",
        "simulated_fleet",
    ):
        assert required_existing_job in jobs, f"Existing job {required_existing_job!r} was lost"

    assert "ai-agent-backend" in jobs
    agent_job = jobs["ai-agent-backend"]
    assert agent_job["metrics_path"] == "/metrics"
    targets = agent_job["static_configs"][0]["targets"]
    assert "host.docker.internal:8008" in targets
    assert "host.docker.internal:8000" in targets
    assert "localhost:8008" in targets
    assert "localhost:8000" in targets


def test_alert_rules_contains_all_seventeen_golden_signal_rules():
    cfg = yaml.safe_load(ALERT_RULES_PATH.read_text(encoding="utf-8"))
    groups = cfg["groups"]
    assert len(groups) == 1
    assert groups[0]["name"] == "ai-agent-golden-signals"

    rules = groups[0]["rules"]
    assert len(rules) == 17

    signals_count: dict[str, int] = {}
    for rule in rules:
        assert rule.get("alert"), "Alert rule missing 'alert' name"
        assert rule.get("expr"), f"Alert {rule['alert']} missing 'expr'"
        assert rule.get("for"), f"Alert {rule['alert']} missing 'for' duration"
        labels = rule.get("labels", {})
        assert labels.get("severity") in {"warning", "critical"}
        assert labels.get("service") == "ai-agent-backend"
        signal = labels.get("signal")
        signals_count[signal] = signals_count.get(signal, 0) + 1
        annotations = rule.get("annotations", {})
        assert annotations.get("summary")
        assert annotations.get("description")

    assert signals_count == {
        "availability": 1,
        "latency": 4,
        "traffic": 3,
        "errors": 5,
        "saturation": 4,
    }


def test_compose_files_mount_alert_rules_extra_hosts_and_canonical_dashboards():
    for compose_path in (COMPOSE_MAIN_PATH, COMPOSE_MON_PATH):
        cfg = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        prom = cfg["services"]["prometheus"]
        assert "./prometheus/alert_rules.yml:/etc/prometheus/alert_rules.yml:ro" in prom["volumes"]
        assert "host.docker.internal:host-gateway" in prom.get("extra_hosts", [])

        grafana = cfg["services"]["grafana"]
        assert "./grafana/provisioning:/etc/grafana/provisioning:ro" in grafana["volumes"]
        assert "./grafana/dashboards:/var/lib/grafana/dashboards:ro" in grafana["volumes"]


def test_smoke_test_default_url_and_missing_metric_detection(monkeypatch):
    mod = _load_smoke_module()

    monkeypatch.delenv("AGENT_URL", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    assert mod.default_agent_url() == "http://localhost:8008"

    monkeypatch.setenv("PORT", "9001")
    assert mod.default_agent_url() == "http://localhost:9001"

    monkeypatch.setenv("AGENT_URL", "http://agent.internal:8008/")
    assert mod.default_agent_url() == "http://agent.internal:8008"

    full_metrics = "\n".join(f"# TYPE {m} counter\n{m} 1.0" for m in mod.REQUIRED_METRICS)
    assert mod.find_missing_metrics(full_metrics) == []

    partial_metrics = "# TYPE adk_build_info gauge\nadk_build_info 1.0\n"
    missing = mod.find_missing_metrics(partial_metrics)
    assert "adk_build_info" not in missing
    assert "adk_request_duration_seconds" in missing


def test_smoke_test_checks_pass_warn_and_fail_paths():
    mod = _load_smoke_module()

    def _mock_response(status_code: int, text: str = "", json_data=None, headers=None):
        resp = MagicMock(spec=httpx.Response)
        resp.status_code = status_code
        resp.text = text
        resp.headers = headers or {}
        resp.json.return_value = json_data if json_data is not None else {}
        return resp

    full_metrics = "\n".join(f"{m} 1.0" for m in mod.REQUIRED_METRICS)
    client = MagicMock(spec=httpx.Client)

    # 1. Agent metrics PASS
    client.get.return_value = _mock_response(
        200, text=full_metrics, headers={"x-request-id": "req-1234567890ab"}
    )
    res_metrics = mod.check_agent_metrics("http://localhost:8008", client=client)
    assert res_metrics.status == "PASS"

    # 2. Agent query returns 401 -> WARN (graceful auth handling)
    client.post.return_value = _mock_response(401, text="Unauthorized")
    res_query_auth = mod.check_agent_query("http://localhost:8008", client=client)
    assert res_query_auth.status == "WARN"

    # 3. Prometheus targets PASS
    client.get.return_value = _mock_response(
        200,
        json_data={
            "data": {
                "activeTargets": [
                    {
                        "labels": {"job": "ai-agent-backend"},
                        "health": "up",
                        "scrapeUrl": "http://host.docker.internal:8008/metrics",
                    }
                ]
            }
        },
    )
    res_targets = mod.check_prometheus_targets("http://localhost:9090", client=client)
    assert res_targets.status == "PASS"

    # 4. Prometheus rules PASS with 17 rules
    client.get.return_value = _mock_response(
        200,
        json_data={
            "data": {
                "groups": [
                    {
                        "name": "ai-agent-golden-signals",
                        "rules": [{"name": f"Rule{i}"} for i in range(17)],
                    }
                ]
            }
        },
    )
    res_rules = mod.check_prometheus_rules("http://localhost:9090", client=client)
    assert res_rules.status == "PASS"

    # 5. Grafana health PASS
    client.get.return_value = _mock_response(
        200, json_data={"database": "ok", "version": "11.5.2"}
    )
    res_grafana = mod.check_grafana_health("http://localhost:3000", client=client)
    assert res_grafana.status == "PASS"


def test_smoke_test_main_exit_codes():
    mod = _load_smoke_module()
    with patch.object(
        mod,
        "run_smoke_test",
        return_value=[
            mod.CheckResult("agent_metrics", "PASS", "ok"),
            mod.CheckResult("agent_query", "WARN", "auth enabled"),
        ],
    ):
        assert mod.main(["--skip-prometheus", "--skip-grafana"]) == 0

    with patch.object(
        mod,
        "run_smoke_test",
        return_value=[mod.CheckResult("agent_metrics", "FAIL", "down")],
    ):
        assert mod.main(["--skip-prometheus", "--skip-grafana"]) == 1
