"""Exercise the shell steps that create CI artifacts without running provider or database suites."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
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


@pytest.mark.skipif(shutil.which("gpg") is None, reason="Requires GnuPG")
def test_ocr_encrypts_and_redacts_incomplete_reviews(tmp_path: Path) -> None:
    jobs = yaml.safe_load((GITHUB / "workflows/ocr-sweep.yml").read_text())["jobs"]
    plan = jobs["plan"]["steps"][0]["run"]
    report = next(step["run"] for step in jobs["sweep"]["steps"] if step.get("id") == "coverage")
    output = tmp_path / "outputs"
    summary = tmp_path / "summary"
    # A short socket path is required for the ephemeral GnuPG agent.
    with tempfile.TemporaryDirectory() as home:
        env = {
            **os.environ,
            "GNUPGHOME": home,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
            "PRIMARY": "dev/v2.1.0",
            "BRANCH": "",
            "MAINTAINED": "",
            "MODE": "delta",
            "REPORT_KEY": "",
        }

        def run(*cmd: str, check: bool = True) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                cmd, cwd=tmp_path, env=env, capture_output=True, text=True, check=check, timeout=15
            )

        shell = ("bash", "-eo", "pipefail", "-c")
        assert run(*shell, plan, check=False).returncode != 0
        env["REPORT_KEY"] = "invalid"
        assert run(*shell, plan, check=False).returncode != 0
        generated = run(
            "gpg",
            "--batch",
            "--pinentry-mode",
            "loopback",
            "--passphrase",
            "",
            "--quick-gen-key",
            "CI <ci@example.invalid>",
            "rsa2048",
            "encr",
            "1d",
            check=False,
        )
        if "No agent running" in generated.stderr and not os.environ.get("GITHUB_ACTIONS"):
            pytest.skip("Local sandbox cannot start the GnuPG agent")
        generated.check_returncode()
        env["REPORT_KEY"] = run("gpg", "--armor", "--export", "ci@example.invalid").stdout
        run(*shell, plan)
        assert 'branches=["dev/v2.1.0", "main"]' in output.read_text()
        env["MODE"] = "full"
        run(*shell, plan)
        assert output.read_text().endswith('branches=["dev/v2.1.0"]\n')
        env["BRANCH"] = "feat/untrusted"
        assert run(*shell, plan, check=False).returncode != 0
        finding = "private-review-detail"
        body = json.dumps(
            {
                "manifest": {
                    "terminal_state": "complete",
                    "coverage": {"failed": [{"path": finding}]},
                },
                "comments": [{"severity": "critical", "content": finding}],
            }
        )
        (tmp_path / "result.json").write_text(body)
        result = run(*shell, report)
        assert "complete=false" in output.read_text()
        assert (
            finding not in result.stdout + result.stderr + summary.read_text() + output.read_text()
        )
        assert run("gpg", "--batch", "--decrypt", "review.gpg").stdout == body

        for index, (payload, expected) in enumerate(
            [
                ({"status": "complete"}, "true"),
                ({"status": "complete", "summary": {"budget_exceeded": True}}, "false"),
                ({"status": "skipped"}, "false"),
            ]
        ):
            (tmp_path / "review.gpg").rename(tmp_path / f"previous-{index}.gpg")
            (tmp_path / "result.json").write_text(json.dumps(payload))
            run(*shell, report)
            assert output.read_text().endswith(f"complete={expected}\n")
