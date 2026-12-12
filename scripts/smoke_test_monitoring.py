#!/usr/bin/env python3
"""End-to-end smoke test for the AI Agent 4 Golden Signals monitoring stack.

Verifies:
  1. Agent ``GET /metrics`` returns 200 OK, emits ``X-Request-ID``, and exposes
     all 12 Golden Signal + build-info metrics.
  2. Optional probe of ``POST /api/v1/query`` (handles ``401``/``403`` as an
     auth warning when OIDC or ``API_KEY`` protection is enabled).
  3. Prometheus ``/api/v1/targets`` reports the ``ai-agent-backend`` job with
     at least one healthy ``up`` target.
  4. Prometheus ``/api/v1/rules`` has the ``ai-agent-golden-signals`` alert
     group loaded with all 17 alerting rules.
  5. Grafana ``/api/health`` reports healthy status.

Usage:
  python3 scripts/smoke_test_monitoring.py
  python3 scripts/smoke_test_monitoring.py --agent-url http://localhost:8008 \\
      --prometheus-url http://localhost:9090 --grafana-url http://localhost:3000
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
import os
import re
import sys

import httpx

REQUIRED_METRICS: tuple[str, ...] = (
    "adk_request_duration_seconds",
    "adk_pipeline_step_duration_seconds",
    "adk_requests_total",
    "adk_llm_tokens_total",
    "adk_query_validation_total",
    "adk_query_empty_results_total",
    "adk_llm_api_errors_total",
    "adk_alert_proposals_total",
    "adk_in_flight_requests",
    "adk_active_sessions_gauge",
    "process_resident_memory_bytes",
    "adk_build_info",
)

EXPECTED_ALERT_RULE_COUNT = 17
EXPECTED_ALERT_GROUP = "ai-agent-golden-signals"
EXPECTED_PROMETHEUS_JOB = "ai-agent-backend"


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a single smoke-test check."""

    name: str
    status: str  # "PASS", "WARN", "FAIL"
    detail: str


def default_agent_url() -> str:
    """Resolve the default agent base URL from ``AGENT_URL`` or ``PORT``."""
    configured = os.environ.get("AGENT_URL", "").strip()
    if configured:
        return configured.rstrip("/")
    port = os.environ.get("PORT", "8008").strip() or "8008"
    return f"http://localhost:{port}"


def find_missing_metrics(
    metrics_text: str,
    required: Sequence[str] = REQUIRED_METRICS,
) -> list[str]:
    """Return required metric names not found in Prometheus exposition text."""
    missing: list[str] = []
    for metric_name in required:
        pattern = re.compile(
            rf"^(?:#\s*(?:HELP|TYPE)\s+{re.escape(metric_name)}\b|"
            rf"{re.escape(metric_name)}(?:_bucket|_count|_sum|_total)?(?:\{{|\s))",
            re.MULTILINE,
        )
        if not pattern.search(metrics_text):
            missing.append(metric_name)
    return missing


def check_agent_metrics(
    agent_url: str,
    timeout: float = 10.0,
    client: httpx.Client | None = None,
) -> CheckResult:
    """Verify ``GET /metrics`` is reachable and exports all 12 metrics."""
    url = f"{agent_url.rstrip('/')}/metrics"
    try:
        if client is None:
            response = httpx.get(url, timeout=timeout)
        else:
            response = client.get(url, timeout=timeout)
    except httpx.HTTPError as exc:
        return CheckResult("agent_metrics", "FAIL", f"Request to {url} failed: {exc}")

    if response.status_code != 200:
        return CheckResult(
            "agent_metrics",
            "FAIL",
            f"{url} returned HTTP {response.status_code} (expected 200).",
        )

    missing = find_missing_metrics(response.text)
    if missing:
        return CheckResult(
            "agent_metrics",
            "FAIL",
            f"Missing {len(missing)} required metric(s): {', '.join(missing)}",
        )

    request_id = response.headers.get("x-request-id", "").strip()
    if not request_id:
        return CheckResult(
            "agent_metrics",
            "WARN",
            f"All {len(REQUIRED_METRICS)} metrics present, but X-Request-ID header was absent.",
        )

    return CheckResult(
        "agent_metrics",
        "PASS",
        f"All {len(REQUIRED_METRICS)} metrics exported on {url} (X-Request-ID={request_id}).",
    )


def check_agent_query(
    agent_url: str,
    api_key: str = "",
    timeout: float = 10.0,
    client: httpx.Client | None = None,
) -> CheckResult:
    """Probe ``POST /api/v1/query`` and handle auth-protected deployments gracefully."""
    url = f"{agent_url.rstrip('/')}/api/v1/query"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    payload = {"question": "Check node load average"}

    try:
        if client is None:
            response = httpx.post(url, json=payload, headers=headers, timeout=timeout)
        else:
            response = client.post(url, json=payload, headers=headers, timeout=timeout)
    except httpx.HTTPError as exc:
        return CheckResult("agent_query", "FAIL", f"Request to {url} failed: {exc}")

    if response.status_code in (401, 403):
        return CheckResult(
            "agent_query",
            "WARN",
            f"{url} returned HTTP {response.status_code} (auth/OIDC enabled; "
            "pass --api-key or authenticate via OIDC to probe query execution).",
        )

    if response.status_code >= 500:
        return CheckResult(
            "agent_query",
            "FAIL",
            f"{url} returned HTTP {response.status_code}: {response.text[:200]}",
        )

    request_id = response.headers.get("x-request-id", "").strip()
    return CheckResult(
        "agent_query",
        "PASS",
        f"{url} responded with HTTP {response.status_code}"
        + (f" (X-Request-ID={request_id})." if request_id else "."),
    )


def check_prometheus_targets(
    prometheus_url: str,
    timeout: float = 10.0,
    client: httpx.Client | None = None,
) -> CheckResult:
    """Verify Prometheus has an ``up`` target for ``ai-agent-backend``."""
    url = f"{prometheus_url.rstrip('/')}/api/v1/targets"
    try:
        if client is None:
            response = httpx.get(url, timeout=timeout)
        else:
            response = client.get(url, timeout=timeout)
    except httpx.HTTPError as exc:
        return CheckResult("prometheus_targets", "FAIL", f"Request to {url} failed: {exc}")

    if response.status_code != 200:
        return CheckResult(
            "prometheus_targets",
            "FAIL",
            f"{url} returned HTTP {response.status_code}.",
        )

    data = response.json()
    active_targets = data.get("data", {}).get("activeTargets", [])
    agent_targets = [
        target
        for target in active_targets
        if target.get("labels", {}).get("job") == EXPECTED_PROMETHEUS_JOB
    ]
    if not agent_targets:
        return CheckResult(
            "prometheus_targets",
            "FAIL",
            f"No active targets found for job '{EXPECTED_PROMETHEUS_JOB}'.",
        )

    healthy = [t for t in agent_targets if t.get("health") == "up"]
    if not healthy:
        errors = "; ".join(
            f"{t.get('scrapeUrl', '?')}: {t.get('lastError', 'down')}"
            for t in agent_targets
        )
        return CheckResult(
            "prometheus_targets",
            "FAIL",
            f"No '{EXPECTED_PROMETHEUS_JOB}' targets are UP ({errors}).",
        )

    up_urls = ", ".join(t.get("scrapeUrl", "?") for t in healthy)
    return CheckResult(
        "prometheus_targets",
        "PASS",
        f"{len(healthy)}/{len(agent_targets)} '{EXPECTED_PROMETHEUS_JOB}' target(s) UP: {up_urls}.",
    )


def check_prometheus_rules(
    prometheus_url: str,
    timeout: float = 10.0,
    client: httpx.Client | None = None,
) -> CheckResult:
    """Verify Prometheus loaded the 17 Golden Signal alerting rules."""
    url = f"{prometheus_url.rstrip('/')}/api/v1/rules"
    try:
        if client is None:
            response = httpx.get(url, timeout=timeout)
        else:
            response = client.get(url, timeout=timeout)
    except httpx.HTTPError as exc:
        return CheckResult("prometheus_rules", "FAIL", f"Request to {url} failed: {exc}")

    if response.status_code != 200:
        return CheckResult(
            "prometheus_rules",
            "FAIL",
            f"{url} returned HTTP {response.status_code}.",
        )

    groups = response.json().get("data", {}).get("groups", [])
    matching = [g for g in groups if g.get("name") == EXPECTED_ALERT_GROUP]
    if not matching:
        return CheckResult(
            "prometheus_rules",
            "FAIL",
            f"Alert rule group '{EXPECTED_ALERT_GROUP}' is not loaded in Prometheus.",
        )

    rules = matching[0].get("rules", [])
    if len(rules) < EXPECTED_ALERT_RULE_COUNT:
        return CheckResult(
            "prometheus_rules",
            "FAIL",
            f"Expected at least {EXPECTED_ALERT_RULE_COUNT} rules in "
            f"'{EXPECTED_ALERT_GROUP}', found {len(rules)}.",
        )

    return CheckResult(
        "prometheus_rules",
        "PASS",
        f"Loaded {len(rules)} rules in group '{EXPECTED_ALERT_GROUP}'.",
    )


def check_grafana_health(
    grafana_url: str,
    timeout: float = 10.0,
    client: httpx.Client | None = None,
) -> CheckResult:
    """Verify Grafana ``/api/health`` reports healthy status."""
    url = f"{grafana_url.rstrip('/')}/api/health"
    try:
        if client is None:
            response = httpx.get(url, timeout=timeout)
        else:
            response = client.get(url, timeout=timeout)
    except httpx.HTTPError as exc:
        return CheckResult("grafana_health", "FAIL", f"Request to {url} failed: {exc}")

    if response.status_code != 200:
        return CheckResult(
            "grafana_health",
            "FAIL",
            f"{url} returned HTTP {response.status_code}.",
        )

    body = response.json()
    if body.get("database") != "ok":
        return CheckResult(
            "grafana_health",
            "WARN",
            f"Grafana reachable but database status is {body.get('database')!r}.",
        )

    return CheckResult(
        "grafana_health",
        "PASS",
        f"Grafana healthy (version={body.get('version', 'unknown')}).",
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Smoke test the AI Agent 4 Golden Signals monitoring stack."
    )
    parser.add_argument(
        "--agent-url",
        default=default_agent_url(),
        help="AI Agent backend base URL (default: $AGENT_URL or http://localhost:${PORT:-8008}).",
    )
    parser.add_argument(
        "--prometheus-url",
        default=os.environ.get("PROMETHEUS_URL", "http://localhost:9090"),
        help="Prometheus base URL (default: $PROMETHEUS_URL or http://localhost:9090).",
    )
    parser.add_argument(
        "--grafana-url",
        default=os.environ.get("GRAFANA_URL", "http://localhost:3000"),
        help="Grafana base URL (default: $GRAFANA_URL or http://localhost:3000).",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("API_KEY", ""),
        help="Optional X-API-Key header for authenticated /api/v1/query probes.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Per-request HTTP timeout in seconds (default: 10.0).",
    )
    parser.add_argument(
        "--skip-query",
        action="store_true",
        help="Skip probing POST /api/v1/query.",
    )
    parser.add_argument(
        "--skip-prometheus",
        action="store_true",
        help="Skip Prometheus target and alert rule checks.",
    )
    parser.add_argument(
        "--skip-grafana",
        action="store_true",
        help="Skip Grafana health check.",
    )
    return parser


def run_smoke_test(args: argparse.Namespace) -> list[CheckResult]:
    """Execute all configured smoke-test checks and return their results."""
    results: list[CheckResult] = [
        check_agent_metrics(args.agent_url, timeout=args.timeout),
    ]
    if not args.skip_query:
        results.append(
            check_agent_query(
                args.agent_url,
                api_key=args.api_key,
                timeout=args.timeout,
            )
        )
    if not args.skip_prometheus:
        results.append(
            check_prometheus_targets(args.prometheus_url, timeout=args.timeout)
        )
        results.append(
            check_prometheus_rules(args.prometheus_url, timeout=args.timeout)
        )
    if not args.skip_grafana:
        results.append(
            check_grafana_health(args.grafana_url, timeout=args.timeout)
        )
    return results


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning 0 on pass/warn and 1 if any check fails."""
    args = build_parser().parse_args(argv)
    results = run_smoke_test(args)

    for result in results:
        print(f"[{result.status}] {result.name}: {result.detail}")

    failures = [r for r in results if r.status == "FAIL"]
    warnings = [r for r in results if r.status == "WARN"]
    print(
        f"\nSummary: {len(results) - len(failures) - len(warnings)} passed, "
        f"{len(warnings)} warning(s), {len(failures)} failed."
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
