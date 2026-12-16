"""The access alerts and the Access dashboard rows watch the series the collector exports."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from harborrag_engine.security import DropReason

pytestmark = pytest.mark.acl

ROOT = Path(__file__).resolve().parents[1]
RULES_DIR = ROOT / "deploy/prometheus"
"""The folder promtool mounts: the alert rules and their promtool tests."""
ALERT_RULES = RULES_DIR / "harborrag_alerts.yml"
ACCESS_ALERTS_TEST = "tests/access_alerts_test.yml"
"""The promtool test of the access alerts, relative to ``RULES_DIR``."""
ACCESS_GROUP = "harborrag-access"
DRIFT_ALERT = "HarborRAGAccessDriftOutOfGrant"
DROPPED_ALERT = "HarborRAGFinalCheckDropped"
DASHBOARD_FOLDER = ROOT / "deploy/grafana/dashboards/online"
ACCESS_DASHBOARDS = ("online-overview", "mcp-retrieval")
ACCESS_ROW = "Access"
DROPS_SERIES = "harborrag_access_final_check_dropped_total"
ACCESS_SERIES = frozenset(
    {
        "harborrag_access_decisions_total",
        "harborrag_access_context_duration_seconds_bucket",
        DROPS_SERIES,
    }
)
"""The Prometheus names of the access instruments, as the collector translates them."""
PROMTOOL_IMAGE_ENV = "HARBORRAG_PROMTOOL_IMAGE"
"""Names the Prometheus image promtool runs from; the ``acl-gates`` job sets it."""
PROMTOOL_TIMEOUT_SECONDS = 600
"""Long enough for the first pull of the Prometheus image."""


def _access_rules() -> dict[str, dict[str, Any]]:
    """Return the rules of the access alert group, keyed by alert name."""
    groups = yaml.safe_load(ALERT_RULES.read_text(encoding="utf-8"))["groups"]
    group = {entry["name"]: entry for entry in groups}[ACCESS_GROUP]
    return {rule["alert"]: rule for rule in group["rules"]}


def _bottom(panel: dict[str, Any]) -> int:
    """Return the grid row just below ``panel``."""
    position = panel["gridPos"]
    return int(position["y"]) + int(position["h"])


def _queried_series(panel: dict[str, Any]) -> set[str]:
    """Return the access series that any query of ``panel`` reads."""
    expressions = [target.get("expr", "") for target in panel.get("targets", [])]
    return {series for series in ACCESS_SERIES if any(series in expr for expr in expressions)}


@pytest.fixture
def promtool_image() -> str:
    """Return the image promtool runs from, skip without one, and fail under CI.

    The skip sits in a fixture so the strict ACL hook sees it.
    """
    image = os.environ.get(PROMTOOL_IMAGE_ENV)
    if not image:
        if os.environ.get("CI"):
            pytest.fail(f"{PROMTOOL_IMAGE_ENV} is required in CI")
        pytest.skip(f"{PROMTOOL_IMAGE_ENV} is not set")
    return image


@pytest.mark.unit
def test_access_alerts_watch_the_translated_names_and_reasons() -> None:
    """The drift alert pages on out-of-scope drops, and every other reason only warns.

    Kills: the drift alert matching ``reason="out_of_grant"``, a reason the final check never
    records, so drift never fires; the drift alert at severity ``warning``, so drift pages
    nobody.
    """
    rules = _access_rules()
    drift = rules[DRIFT_ALERT]
    dropped = rules[DROPPED_ALERT]

    assert DROPS_SERIES in drift["expr"]
    assert f'reason="{DropReason.OUT_OF_SCOPE}"' in drift["expr"]
    assert "offset 5m" in drift["expr"]
    assert DROPS_SERIES in dropped["expr"]
    quiet = f"{DropReason.OUT_OF_SCOPE}|{DropReason.NOT_ACTIVE}"
    assert f'reason!~"{quiet}"' in dropped["expr"]
    assert drift["labels"]["severity"] == "critical"
    assert dropped["labels"]["severity"] == "warning"


@pytest.mark.unit
@pytest.mark.parametrize("dashboard", ACCESS_DASHBOARDS)
def test_access_rows_show_decisions_latency_and_drops(dashboard: str) -> None:
    board = json.loads((DASHBOARD_FOLDER / f"{dashboard}.json").read_text(encoding="utf-8"))
    panels = board["panels"]
    rows = [panel for panel in panels if panel["type"] == "row" and panel["title"] == ACCESS_ROW]
    assert len(rows) == 1
    row_top = rows[0]["gridPos"]["y"]

    below = [panel for panel in panels if panel["gridPos"]["y"] > row_top]
    above = [panel for panel in panels if panel["gridPos"]["y"] < row_top]

    assert set().union(*(_queried_series(panel) for panel in below)) == ACCESS_SERIES
    assert row_top >= max(_bottom(panel) for panel in above)
    assert len({panel["id"] for panel in panels}) == len(panels)


@pytest.mark.integration
def test_access_alert_rules_pass_promtool(promtool_image: str) -> None:
    """Every promtool case of the access alerts passes against the shipped rules.

    Kills: the drift alert's ``unless ... offset 5m`` arm removed, so a drop counter whose
    first sample is already a drop never alerts and the first-sample case fails.
    """
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--volume",
            f"{RULES_DIR}:/rules:ro",
            "--entrypoint",
            "promtool",
            promtool_image,
            "test",
            "rules",
            f"/rules/{ACCESS_ALERTS_TEST}",
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=PROMTOOL_TIMEOUT_SECONDS,
    )

    assert result.returncode == 0, result.stdout + result.stderr
