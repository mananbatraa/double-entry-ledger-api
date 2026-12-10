"""Alert rules, dashboard and runbook stay in step with the metrics the code exports.

promtool (CI) proves the rules behave on hand-written series; these tests prove the
series they select are real: every metric name and label a rule or panel uses must be
exported by ``ledger.metrics``. A typo there would make an alert silently never fire.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from prometheus_client.metrics import MetricWrapperBase

from ledger import metrics
from ledger.db import Database

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "deploy/prometheus/rules/ledger.yml"
RULE_TESTS = ROOT / "deploy/prometheus/tests/ledger.test.yml"
DASHBOARD = ROOT / "deploy/grafana/dashboards/ledger.json"
RUNBOOK = ROOT / "docs/runbook.md"
README = ROOT / "README.md"

# A metric name, not part of a recording rule name such as ``route:ledger_x:p99_5m``.
SELECTOR = re.compile(r"(?<![:\w])(ledger_[a-z0-9_]+)(?![:\w])\s*(?:\{([^}]*)\})?")
MATCHER = re.compile(r"(\w+)\s*(?:=~|!~|!=|=)")
GROUPING = re.compile(r"\b(?:by|without)\s*\(([^)]*)\)")
SAMPLE_SUFFIXES = {"counter": ("_total",), "histogram": ("_bucket", "_count", "_sum")}
# Labels Prometheus itself adds to every scraped series.
TARGET_LABELS = {"job", "instance", "le"}


def load_rules() -> list[dict[str, Any]]:
    doc = yaml.safe_load(RULES.read_text())
    return [r for g in doc["groups"] for r in g["rules"]]


def alerts() -> list[dict[str, Any]]:
    return [r for r in load_rules() if "alert" in r]


def code_metrics() -> list[MetricWrapperBase]:
    return [m for m in vars(metrics).values() if isinstance(m, MetricWrapperBase)]


def primary_name(m: MetricWrapperBase) -> str:
    """The name users write: ``x_total`` for counters, the base name otherwise."""
    return m._name + ("_total" if m._type == "counter" else "")


@pytest.fixture(scope="module")
def exported(db: Database) -> dict[str, set[str]]:
    """Every sample name a query can select -> its label names."""
    out: dict[str, set[str]] = {}
    for m in code_metrics():
        suffixes = SAMPLE_SUFFIXES.get(m._type, ("",))
        for suffix in suffixes:
            out[m._name + suffix] = set(m._labelnames)
    for fam in metrics.LedgerStateCollector(db).collect():  # scrape-time gauges
        assert fam.name not in out, fam.name
        out[fam.name] = {k for s in fam.samples for k in s.labels}
    return out


def expressions() -> list[tuple[str, str]]:
    exprs = [(r.get("alert") or r["record"], r["expr"]) for r in load_rules()]
    spec = importlib.util.spec_from_file_location(
        "gen_dashboard", ROOT / "scripts/gen_dashboard.py"
    )
    assert spec is not None
    assert spec.loader is not None
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    for panel in gen.build()["panels"]:
        for target in panel.get("targets", []):
            exprs.append((f"panel {panel['title']!r}", target["expr"]))
    return exprs


@pytest.mark.parametrize(("where", "expr"), expressions())
def test_rule_and_panel_selectors_use_exported_metrics_and_labels(
    exported: dict[str, set[str]], where: str, expr: str
) -> None:
    used: set[str] = set()
    for name, matchers in SELECTOR.findall(expr):
        assert name in exported, f"{where}: {name} is not exported by ledger.metrics"
        used |= exported[name]
        for label in MATCHER.findall(matchers or ""):
            assert label in exported[name] | TARGET_LABELS, (
                f"{where}: {name} has no label {label!r} (labels: {sorted(exported[name])})"
            )
    if not used:
        return  # e.g. up{job=...} or an expression over recording rules only
    for group in GROUPING.findall(expr):
        for label in (x.strip() for x in group.split(",") if x.strip()):
            assert label in used | TARGET_LABELS, f"{where}: no metric has label {label!r}"


def test_every_alert_has_a_firing_promtool_test() -> None:
    tested = {
        case["alertname"]
        for t in yaml.safe_load(RULE_TESTS.read_text())["tests"]
        for case in t.get("alert_rule_test", [])
        if case.get("exp_alerts")
    }
    missing = {a["alert"] for a in alerts()} - tested
    assert not missing, f"alerts without a firing promtool test: {sorted(missing)}"


def test_every_alert_has_severity_runbook_section_and_readme_row() -> None:
    runbook = RUNBOOK.read_text()
    readme = README.read_text()
    headings = {m.lower() for m in re.findall(r"^## (\w+)$", runbook, flags=re.M)}
    for a in alerts():
        name = a["alert"]
        assert a["labels"]["severity"] in {"page", "ticket"}, name
        anchor = a["annotations"]["runbook"].split("#", 1)[1]
        assert anchor == name.lower(), f"{name}: runbook link #{anchor}"
        assert anchor in headings, f"{name}: no '## {name}' section in docs/runbook.md"
        assert f"`{name}`" in readme, f"{name}: not listed in README"


def test_dashboard_json_is_generated_from_the_script() -> None:
    spec = importlib.util.spec_from_file_location(
        "gen_dashboard", ROOT / "scripts/gen_dashboard.py"
    )
    assert spec is not None
    assert spec.loader is not None
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    assert DASHBOARD.read_text() == gen.render(), "run: uv run python scripts/gen_dashboard.py"


def test_every_exported_metric_is_documented(db: Database) -> None:
    readme = README.read_text()
    names = {primary_name(m) for m in code_metrics()}
    names |= {f.name for f in metrics.LedgerStateCollector(db).collect()}
    names -= {n + s for n in list(names) for s in SAMPLE_SUFFIXES["histogram"]}
    missing = sorted(n for n in names if f"`{n}`" not in readme)
    assert not missing, f"metrics missing from the README: {missing}"
