"""The observability stack's configuration (DESIGN.md §16.4, §16.5): every alert has a
runbook, and every dashboard uses only the data sources Grafana is given. The rules
themselves are tested by Prometheus (`make check-rules`)."""

import json
import re
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).parents[3]
COMPOSE = REPO / "infra" / "compose"
RUNBOOKS = REPO / "docs" / "runbooks"


def _alerts() -> list[dict[str, Any]]:
    rules = yaml.safe_load((COMPOSE / "prometheus" / "rules" / "alerts.yml").read_text())
    return [rule for group in rules["groups"] for rule in group["rules"] if "alert" in rule]


def test_every_alert_has_a_runbook() -> None:
    alerts = _alerts()
    index = (RUNBOOKS / "README.md").read_text()
    assert alerts
    for alert in alerts:
        url = alert["annotations"]["runbook_url"]
        assert url.startswith("docs/runbooks/"), alert["alert"]
        runbook = REPO / url
        assert runbook.is_file(), f"{alert['alert']}: {url} is missing"
        assert alert["alert"] in runbook.read_text(), f"{url} doesn't name {alert['alert']}"
        assert alert["alert"] in index, f"the runbooks' index doesn't list {alert['alert']}"
        assert alert["labels"]["severity"] in ("page", "warning")


def test_every_runbook_is_used() -> None:
    used = {Path(alert["annotations"]["runbook_url"]).name for alert in _alerts()}
    assert {p.name for p in RUNBOOKS.glob("*.md")} - {"README.md"} == used


def test_dashboards_use_the_provisioned_data_sources() -> None:
    provisioned = yaml.safe_load(
        (COMPOSE / "grafana" / "provisioning" / "datasources" / "datasources.yaml").read_text()
    )
    uids = {source["uid"] for source in provisioned["datasources"]}
    boards = sorted((COMPOSE / "grafana" / "dashboards").glob("*.json"))
    assert len(boards) == 5
    seen = set()
    for path in boards:
        board = json.loads(path.read_text())
        assert board["uid"] not in seen
        seen.add(board["uid"])
        for panel in board["panels"]:
            assert panel["datasource"]["uid"] in uids, f"{path.name}: {panel['title']}"
            assert panel["targets"] and all(t["expr"] for t in panel["targets"])


def test_dashboards_use_only_recorded_series_that_exist() -> None:
    rules = yaml.safe_load((COMPOSE / "prometheus" / "rules" / "slos.yml").read_text())
    recorded = {r["record"] for group in rules["groups"] for r in group["rules"] if "record" in r}
    for path in (COMPOSE / "grafana" / "dashboards").glob("*.json"):
        for panel in json.loads(path.read_text())["panels"]:
            for target in panel["targets"]:
                for name in re.findall(r"\b[a-z_]+:[a-z_0-9:]+\b", target["expr"]):
                    assert name in recorded, f"{path.name}: {panel['title']} uses {name}"
