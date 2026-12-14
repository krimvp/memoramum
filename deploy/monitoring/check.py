"""Smoke test the provisioned dashboard, collector metrics and alert rules."""

from __future__ import annotations

import json
import os
import time
from urllib.parse import urlencode
from urllib.request import urlopen


def get(port, path):
    with urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as response:
        return json.load(response)


def check():
    prom = int(os.getenv("MEMORAMUM_PROMETHEUS_PORT", "9090"))
    grafana = int(os.getenv("MEMORAMUM_GRAFANA_PORT", "3000"))
    expected = {
        "memoramum_http_requests_total",
        "http_server_request_duration_seconds_bucket",
        "memoramum_worker_poll_seconds",
        "memoramum_worker_due_seconds",
        "memoramum_worker_runs_total",
    }
    missing = expected
    for _ in range(40):
        try:
            exported = get(prom, "/api/v1/label/__name__/values")["data"]
            missing = expected.difference(exported)
            dashboard = get(grafana, "/api/dashboards/uid/memoramum")["dashboard"]
            groups = get(prom, "/api/v1/rules")["data"]["groups"]
            if (
                not missing
                and len(dashboard["panels"]) >= 6
                and any(
                    group["name"] == "memoramum"
                    and len(group["rules"]) >= 5
                    and all(rule["health"] == "ok" for rule in group["rules"])
                    for group in groups
                )
            ):
                for panel in dashboard["panels"]:
                    query = urlencode({"query": panel["targets"][0]["expr"]})
                    if get(prom, f"/api/v1/query?{query}")["status"] != "success":
                        raise RuntimeError("query failed")
                print(
                    "Verified exported HTTP and worker metrics, dashboard queries and alert rules."
                )
                return
        except (OSError, KeyError, ValueError):
            pass
        time.sleep(2)
    raise SystemExit(
        f"Dashboard, rules or telemetry not ready. Missing series: {sorted(missing)}"
    )


if __name__ == "__main__":
    check()
