"""An alert that nobody can act on is noise. promtool checks that they fire (make alerts); this checks the rest."""

import json
import pathlib
import re

from app.config import Settings

ROOT = pathlib.Path(__file__).resolve().parents[2]
RULES = (ROOT / "deploy/prometheus/rules.yml").read_text()
ALERTS = {name: block for name, block in re.findall(r"- alert: (\w+)\n(.*?)(?=\n      - |\n  - name|\Z)", RULES, re.S)}
METRIC = re.compile(r"\bhookdrill_[a-z0-9_]+")


def test_every_alert_has_a_severity_a_test_and_a_page_in_the_runbook() -> None:
    runbook = (ROOT / "docs/runbook.md").read_text()
    tested = "".join(p.read_text() for p in (ROOT / "deploy/prometheus").glob("*.test.yml"))
    assert len(ALERTS) >= 12
    for name, block in ALERTS.items():
        assert re.search(r"severity: (page|ticket)", block), name
        assert f"runbook: docs/runbook.md#{name.lower()}\n" in block + "\n", name
        assert f"\n## {name}\n" in runbook, f"{name} has no section in the runbook"
        assert re.search(rf"alertname: {name}, exp_alerts: \[\]|alertname: {name}\n", tested), f"{name} is not tested"
    assert set(re.findall(r"^## (Hookdrill\w+)", runbook, re.M)) == set(ALERTS)  # no page for an alert that is gone


def test_rules_and_dashboard_only_use_metrics_that_exist() -> None:
    source = (ROOT / "app/metrics.py").read_text()
    known = set(re.findall(r'"(hookdrill_[a-z0-9_]+)"', source))
    dashboard = json.loads((ROOT / "deploy/grafana/dashboards/hookdrill.json").read_text())
    used = METRIC.findall(RULES) + [
        m for p in dashboard["panels"] for t in p.get("targets", []) for m in METRIC.findall(t["expr"])
    ]
    assert {re.sub(r"_(bucket|count|sum)$", "", m) for m in used} <= known
    recorded = set(re.findall(r"record: (hookdrill:\S+)", RULES))
    asked = {
        m for p in dashboard["panels"] for t in p.get("targets", []) for m in re.findall(r"hookdrill:[\w:]+", t["expr"])
    }
    assert asked <= recorded


def test_the_runbook_only_names_settings_that_exist() -> None:
    settings = {f"HOOKDRILL_{f.upper()}" for f in Settings.model_fields}
    assert set(re.findall(r"HOOKDRILL_[A-Z_]+", (ROOT / "docs/runbook.md").read_text())) <= settings
