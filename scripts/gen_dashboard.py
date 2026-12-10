"""Generate the provisioned Grafana dashboard (deploy/grafana/dashboards/ledger.json).

Run ``uv run python scripts/gen_dashboard.py`` after changing a panel; a test fails if the
committed JSON is out of date or a panel queries a metric the service does not export.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parents[1] / "deploy/grafana/dashboards/ledger.json"
DS = {"type": "prometheus", "uid": "prometheus"}


class Layout:
    def __init__(self) -> None:
        self.y = 0
        self.x = 0
        self.id = 0
        self.panels: list[dict[str, Any]] = []

    def row(self, title: str) -> None:
        if self.x:
            self.y += 8
            self.x = 0
        self.id += 1
        self.panels.append(
            {
                "type": "row",
                "id": self.id,
                "title": title,
                "collapsed": False,
                "gridPos": {"h": 1, "w": 24, "x": 0, "y": self.y},
            }
        )
        self.y += 1

    def panel(
        self,
        title: str,
        targets: list[tuple[str, str]],
        *,
        kind: str = "timeseries",
        unit: str = "short",
        width: int = 8,
        height: int = 8,
        description: str = "",
        thresholds: list[tuple[float, str]] | None = None,
        stack: bool = False,
    ) -> None:
        if self.x + width > 24:
            self.y += height
            self.x = 0
        self.id += 1
        steps: list[dict[str, Any]] = [{"color": "green", "value": None}]
        steps += [{"color": c, "value": v} for v, c in thresholds or []]
        custom: dict[str, Any] = {}
        if kind == "timeseries":
            custom = {
                "lineWidth": 1,
                "fillOpacity": 20 if stack else 10,
                "stacking": {"mode": "normal" if stack else "none"},
                "showPoints": "never",
            }
        self.panels.append(
            {
                "type": kind,
                "id": self.id,
                "title": title,
                "description": description,
                "datasource": DS,
                "gridPos": {"h": height, "w": width, "x": self.x, "y": self.y},
                "fieldConfig": {
                    "defaults": {
                        "unit": unit,
                        "custom": custom,
                        "thresholds": {"mode": "absolute", "steps": steps},
                    },
                    "overrides": [],
                },
                "options": {"legend": {"displayMode": "list", "placement": "bottom"}}
                if kind == "timeseries"
                else {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "background"},
                "targets": [
                    {"refId": chr(65 + i), "datasource": DS, "expr": expr, "legendFormat": legend}
                    for i, (expr, legend) in enumerate(targets)
                ],
            }
        )
        self.x += width


def build() -> dict[str, Any]:
    p = Layout()
    p.row("Service level")
    p.panel(
        "Availability (30-day SLO 99.9%)",
        [("1 - ledger:http_error_ratio:rate1h", "last hour")],
        kind="stat",
        unit="percentunit",
        width=6,
        thresholds=None,
        description="Share of non-5xx responses over the last hour.",
    )
    p.panel(
        "Error budget burn rate",
        [
            ("ledger:http_error_ratio:rate5m / 0.001", "5m"),
            ("ledger:http_error_ratio:rate1h / 0.001", "1h"),
            ("ledger:http_error_ratio:rate6h / 0.001", "6h"),
        ],
        width=9,
        thresholds=[(6, "orange"), (14.4, "red")],
        description="1 = spending the budget exactly over 30 days; 14.4 pages, 6 tickets.",
    )
    p.panel(
        "Webhook deliveries overdue (max lag)",
        [("max(ledger_webhook_delivery_lag_seconds)", "lag")],
        kind="stat",
        unit="s",
        width=9,
        thresholds=[(60, "orange"), (120, "red")],
    )

    p.row("HTTP API")
    p.panel(
        "Requests/s by route",
        [
            (
                "sum by (method, route) (rate(ledger_http_requests_total[$__rate_interval]))",
                "{{method}} {{route}}",
            )
        ],
        unit="reqps",
    )
    p.panel(
        "Responses/s by status",
        [("sum by (status) (rate(ledger_http_requests_total[$__rate_interval]))", "{{status}}")],
        unit="reqps",
        stack=True,
    )
    p.panel(
        "p99 latency by route",
        [("route:ledger_http_request_duration_seconds:p99_5m", "{{method}} {{route}}")],
        unit="s",
    )

    p.row("Ledger")
    p.panel(
        "Entries committed/s",
        [("sum by (kind) (rate(ledger_entries_total[$__rate_interval]))", "{{kind}}")],
        unit="ops",
    )
    p.panel(
        "Volume moved (minor units/s)",
        [
            (
                "sum by (currency) (rate(ledger_volume_minor_units_total[$__rate_interval]))",
                "{{currency}}",
            )
        ],
    )
    p.panel(
        "Transaction conflicts",
        [
            (
                "sum by (sqlstate) (rate(ledger_tx_retries_total[$__rate_interval]))",
                "retried {{sqlstate}}",
            ),
            (
                "sum by (sqlstate) (rate(ledger_tx_retries_exhausted_total[$__rate_interval]))",
                "exhausted {{sqlstate}}",
            ),
            (
                "sum by (scope) (rate(ledger_idempotent_replays_total[$__rate_interval]))",
                "replay {{scope}}",
            ),
        ],
        unit="ops",
        description="40001 serialization failure, 40P01 deadlock; replays are answered "
        "from the idempotency store.",
    )

    p.row("Webhooks")
    p.panel(
        "Attempts/s by outcome",
        [
            (
                "sum by (outcome) (rate(ledger_webhook_attempts_total[$__rate_interval]))",
                "{{outcome}}",
            )
        ],
        unit="ops",
        stack=True,
    )
    p.panel(
        "Queue",
        [
            ("max(ledger_webhook_pending_deliveries)", "pending"),
            ("max(ledger_webhook_due_deliveries)", "due now"),
            ("max(ledger_webhook_held_deliveries)", "held by open circuits"),
        ],
    )
    p.panel(
        "Delivery age",
        [
            ("max(ledger_webhook_delivery_lag_seconds)", "most overdue"),
            ("max(ledger_webhook_oldest_pending_age_seconds)", "oldest undelivered"),
        ],
        unit="s",
    )
    p.panel(
        "Settled deliveries",
        [
            (
                "sum by (status, reason) "
                "(increase(ledger_webhook_deliveries_settled_total[$__rate_interval]))",
                "{{status}} ({{reason}})",
            )
        ],
        stack=True,
    )
    p.panel(
        "Attempt latency p50 / p99",
        [
            (
                "histogram_quantile(0.5, sum by (le) "
                "(rate(ledger_webhook_attempt_duration_seconds_bucket[$__rate_interval])))",
                "p50",
            ),
            (
                "histogram_quantile(0.99, sum by (le) "
                "(rate(ledger_webhook_attempt_duration_seconds_bucket[$__rate_interval])))",
                "p99",
            ),
        ],
        unit="s",
    )
    p.panel(
        "Circuit breakers",
        [
            ("max(ledger_webhook_open_circuits)", "open circuits"),
            (
                "sum by (to) (increase(ledger_webhook_circuit_transitions_total"
                "[$__rate_interval]))",
                "to {{to}}",
            ),
        ],
    )
    p.panel(
        "Endpoints",
        [("max by (enabled) (ledger_webhook_endpoints)", "enabled={{enabled}}")],
        kind="stat",
    )

    p.row("Reconciliation")
    p.panel(
        "Runs by status",
        [
            (
                "sum by (status) (increase(ledger_reconciliations_total[$__rate_interval]))",
                "{{status}}",
            )
        ],
        stack=True,
        width=12,
    )
    p.panel(
        "Statement lines by outcome",
        [
            (
                "sum by (kind) (increase(ledger_reconciliation_items_total[$__rate_interval]))",
                "{{kind}}",
            )
        ],
        stack=True,
        width=12,
    )

    return {
        "uid": "ledger-overview",
        "title": "Ledger overview",
        "tags": ["ledger"],
        "timezone": "browser",
        "schemaVersion": 41,
        "version": 1,
        "editable": True,
        "refresh": "10s",
        "time": {"from": "now-30m", "to": "now"},
        "panels": p.panels,
        "templating": {"list": []},
        "annotations": {"list": []},
    }


def render() -> str:
    return json.dumps(build(), indent=2) + "\n"


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(0 if OUT.read_text() == render() else 1)
    OUT.write_text(render())
    print(f"wrote {OUT}")
