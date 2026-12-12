"""Validation tests for the Golden Signals Grafana dashboard and canonical provisioning."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_PATH = REPO_ROOT / "grafana" / "dashboards" / "ai_agent_golden_signals.json"
DATASOURCES_DIR = REPO_ROOT / "grafana" / "provisioning" / "datasources"
DASHBOARDS_PROV_DIR = REPO_ROOT / "grafana" / "provisioning" / "dashboards"
CANONICAL_PROMETHEUS_UID = "PBFA97CFB590B2093"


def _load_dashboard() -> dict:
    return json.loads(DASHBOARD_PATH.read_text(encoding="utf-8"))


def test_dashboard_file_structure_and_metadata():
    assert DASHBOARD_PATH.exists(), "Golden Signals dashboard JSON is missing"
    dashboard = _load_dashboard()

    assert dashboard["uid"] == "ai-agent-golden-signals"
    assert "Golden Signals" in dashboard["title"]
    assert dashboard["refresh"] == "15s"
    assert {"ai-agent", "golden-signals", "prometheus", "sre"}.issubset(
        set(dashboard.get("tags", []))
    )
    assert isinstance(dashboard.get("panels"), list) and len(dashboard["panels"]) >= 15


def test_dashboard_contains_all_four_golden_signal_rows():
    dashboard = _load_dashboard()
    row_titles = [p["title"] for p in dashboard["panels"] if p.get("type") == "row"]

    assert len(row_titles) == 4
    assert any("Signal 1: Latency" in t for t in row_titles)
    assert any("Signal 2: Traffic" in t for t in row_titles)
    assert any("Signal 3: Errors" in t for t in row_titles)
    assert any("Signal 4: Saturation" in t for t in row_titles)


def test_dashboard_promql_covers_all_golden_signal_metrics():
    dashboard = _load_dashboard()
    all_exprs = "\n".join(
        target.get("expr", "")
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
    )

    expected_metrics = (
        "adk_request_duration_seconds_bucket",
        "adk_pipeline_step_duration_seconds_bucket",
        "adk_requests_total",
        "adk_llm_tokens_total",
        "adk_query_validation_total",
        "adk_query_empty_results_total",
        "adk_llm_api_errors_total",
        "adk_alert_proposals_total",
        "adk_in_flight_requests",
        "adk_active_sessions_gauge",
        "process_resident_memory_bytes",
    )
    for metric in expected_metrics:
        assert metric in all_exprs, f"Dashboard is missing PromQL query for {metric}"


def test_dashboard_sla_thresholds_and_canonical_datasource_uid():
    dashboard = _load_dashboard()
    panels_by_id = {p["id"]: p for p in dashboard["panels"]}

    # Latency SLA thresholds: warning 4s, critical 8s
    latency_steps = panels_by_id[1]["fieldConfig"]["defaults"]["thresholds"]["steps"]
    threshold_values = [step["value"] for step in latency_steps if step["value"] is not None]
    assert 4 in threshold_values and 8 in threshold_values

    # Every non-row panel and target must reference canonical Prometheus UID
    for panel in dashboard["panels"]:
        if panel.get("type") == "row":
            continue
        ds = panel.get("datasource")
        if ds is not None:
            assert ds.get("uid") == CANONICAL_PROMETHEUS_UID, (
                f"Panel {panel['id']} ({panel['title']}) uses non-canonical datasource UID {ds}"
            )
        for target in panel.get("targets", []):
            t_ds = target.get("datasource")
            if t_ds is not None:
                assert t_ds.get("uid") == CANONICAL_PROMETHEUS_UID, (
                    f"Target in panel {panel['id']} uses non-canonical datasource UID {t_ds}"
                )


def test_canonical_grafana_provisioning_has_no_duplicate_files():
    datasources_file = DATASOURCES_DIR / "datasources.yml"
    dashboards_file = DASHBOARDS_PROV_DIR / "dashboards.yml"

    assert datasources_file.exists()
    assert dashboards_file.exists()
    # Prevent duplicate provisioning collision (datasource.yml / dashboard.yml)
    assert not (DATASOURCES_DIR / "datasource.yml").exists()
    assert not (DASHBOARDS_PROV_DIR / "dashboard.yml").exists()

    ds_cfg = yaml.safe_load(datasources_file.read_text(encoding="utf-8"))
    prom_entries = [d for d in ds_cfg["datasources"] if d["type"] == "prometheus"]
    assert len(prom_entries) == 1
    assert prom_entries[0]["uid"] == CANONICAL_PROMETHEUS_UID
    assert prom_entries[0]["url"] == "http://prometheus:9090"
    assert prom_entries[0]["isDefault"] is True

    dash_cfg = yaml.safe_load(dashboards_file.read_text(encoding="utf-8"))
    providers = dash_cfg["providers"]
    assert len(providers) >= 1
    assert providers[0]["options"]["path"] == "/var/lib/grafana/dashboards"
