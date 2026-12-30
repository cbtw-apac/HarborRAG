"""Exercise the shell steps that create CI artifacts without running provider or database suites."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest
import yaml
from coverage import CoverageData
from scripts import ci_plan

pytestmark = [pytest.mark.unit, pytest.mark.workflow]
GITHUB = Path(__file__).resolve().parents[1] / ".github"


def test_package_reports_include_coverage_from_the_acl_job(tmp_path: Path) -> None:
    jobs = yaml.safe_load((GITHUB / "workflows/test.yml").read_text())["jobs"]
    gate = jobs["coverage-gate"]
    assert gate["if"] == "needs.plan.outputs.scope == 'full'"
    assert "coverage xml" not in str(jobs["test-packages"])
    combine = next(step["run"] for step in gate["steps"] if step.get("id") == "combined")
    action = gate["steps"][-1]["uses"]
    steps = yaml.safe_load((GITHUB.parent / action / "action.yml").read_text())["runs"]["steps"]
    uploads = {step["with"]["name"] for step in steps if "upload-artifact" in step.get("uses", "")}
    assert uploads == {"coverage-" + pkg + "-${{ github.run_id }}" for pkg in ci_plan.packages()}

    package = "harborrag-runtime"
    module = tmp_path / "packages" / package / "src" / "example.py"
    module.parent.mkdir(parents=True)
    module.write_text("first = 1\nsecond = 2\n")
    (tmp_path / "covdata").mkdir()
    for suite in (package, "integration", "acl-adapters", "acl-runtime", "acl-remaining"):
        data = CoverageData(basename=str(tmp_path / "covdata" / f"coverage.{suite}"))
        data.add_lines({str(module): {2} if suite == "acl-runtime" else {1}})
        data.write()

    script = combine + "\n" + steps[0]["run"]
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]]),
            "SUITES": package,
            "PACKAGES": package,
            "COVERAGE_FILE": ".coverage",
        },
        check=True,
    )
    report = ElementTree.parse(tmp_path / f"coverage-{package}.xml")
    assert report.getroot().attrib["lines-covered"] == "2"
    assert (tmp_path / f"htmlcov-{package}" / "index.html").is_file()


@pytest.mark.skipif(shutil.which("jq") is None, reason="The OCR shell steps require jq")
@pytest.mark.parametrize(
    ("schedule", "branch", "mode", "branches"),
    [
        ("0 1 * * 0", "", "delta", ["dev/v2.1.0", "main"]),
        ("0 2 1 * *", "", "full", ["dev/v2.1.0"]),
        ("", "main", "delta", ["main"]),
    ],
)
def test_ocr_plan_selects_scheduled_and_manual_branches(
    tmp_path: Path, schedule: str, branch: str, mode: str, branches: list[str]
) -> None:
    jobs = yaml.safe_load((GITHUB / "workflows/ocr-sweep.yml").read_text())["jobs"]
    plan = next(step["run"] for step in jobs["plan"]["steps"] if step.get("id") == "plan")
    output = tmp_path / "outputs"
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", plan],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_OUTPUT": str(output),
            "INPUT_MODE": "delta" if branch else "",
            "INPUT_BRANCH": branch,
            "VAR_BRANCH": "dev/v2.1.0",
            "SCHEDULE": schedule,
        },
        check=True,
    )
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values["mode"] == mode
    assert json.loads(values["branches"]) == branches


@pytest.mark.skipif(shutil.which("jq") is None, reason="The OCR shell steps require jq")
@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"status": "complete"}, "true"),
        ({"status": "skipped"}, "true"),
        ({"status": "partial", "summary": {"budget_exceeded": True}}, "false"),
        (
            {
                "manifest": {
                    "terminal_state": "complete",
                    "coverage": {"failed": [{"path": "a.py"}]},
                }
            },
            "false",
        ),
    ],
)
def test_ocr_completion_uses_manifest_failures(
    tmp_path: Path, payload: dict, expected: str
) -> None:
    jobs = yaml.safe_load((GITHUB / "workflows/ocr-sweep.yml").read_text())["jobs"]
    report = next(step["run"] for step in jobs["sweep"]["steps"] if step.get("id") == "coverage")
    output = tmp_path / "outputs"
    (tmp_path / "result.json").write_text(json.dumps(payload))
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", report],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_OUTPUT": str(output), "MODE": "delta"},
        check=True,
    )
    assert output.read_text().strip() == f"complete={expected}"


@pytest.mark.skipif(
    shutil.which("node") is None, reason="Requires Node.js to run the coverage page"
)
@pytest.mark.parametrize(
    ("status", "scope", "message"),
    [
        ("success", "full", "Full test suite passed"),
        ("success", "draft", "Selected checks passed (draft scope)"),
        ("success", "affected", "Selected checks passed (affected scope)"),
        ("success", None, "Checks passed (scope unavailable)"),
        ("failure", "full", "CI checks failed"),
    ],
)
def test_coverage_page_reports_the_certified_scope(
    status: str, scope: str | None, message: str
) -> None:
    template = GITHUB.parent / "website/templates/coverage-index.html"
    script = template.read_text().split("<script>")[1].split("</script>")[0]
    # Run the page with local fetch responses and just the banner elements.
    browser = """
        const status = JSON.parse(process.argv[1]);
        const banner = {classList: {remove() {}}};
        const elements = {'test-status-banner': banner, 'status-indicator': {}, 'status-text': {}};
        const document = {getElementById: id => elements[id]};
        const fetch = async path => ({
            ok: true, json: async () => path === '../test-results/status.json' ? status : {files: {}}
        });
        setImmediate(() => console.log(elements['status-text'].textContent));
    """
    payload = {"overall_status": status}
    if scope is not None:
        payload["scope"] = scope
    result = subprocess.run(
        ["node", "-e", browser + script, json.dumps(payload)],
        capture_output=True,
        check=True,
        text=True,
    )
    assert result.stdout.strip() == message
