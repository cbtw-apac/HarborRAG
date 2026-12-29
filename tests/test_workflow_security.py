"""Supply-chain invariants for privileged GitHub Actions workflows."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.workflow]

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
ACTION_USE = re.compile(r"^\s*-?\s*uses:\s*[^@\s]+@([^\s#]+)", re.MULTILINE)
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")


def _workflow(name: str) -> dict[str, object]:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def test_every_third_party_action_is_pinned_to_a_commit() -> None:
    unpinned: list[str] = []
    actions = ROOT / ".github/actions"
    for path in [*sorted(WORKFLOWS.glob("*.yml")), *sorted(actions.glob("*/action.yml"))]:
        content = path.read_text(encoding="utf-8")
        for reference in ACTION_USE.findall(content):
            if COMMIT_SHA.fullmatch(reference) is None:
                unpinned.append(f"{path.name}: @{reference}")

    assert not unpinned, f"mutable GitHub Action references: {unpinned}"


def test_checkout_credentials_are_not_persisted() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = _workflow(path.name)
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                if str(step.get("uses", "")).startswith("actions/checkout@"):
                    assert step.get("with", {}).get("persist-credentials") is False, path.name


def test_contract_client_build_is_locked_and_audited() -> None:
    workflow = (WORKFLOWS / "contract.yml").read_text(encoding="utf-8")

    assert (ROOT / "clients/typescript/package-lock.json").is_file()
    assert "npm ci --ignore-scripts" in workflow
    assert "npm audit --audit-level=moderate" in workflow
    assert "npm ci || npm install" not in workflow
    assert "tufin/oasdiff:v1.23.0" in workflow
    assert "tufin/oasdiff:v1.23.0@sha256:" not in workflow


def test_python_lock_is_audited_in_quality_gates() -> None:
    workflow = (WORKFLOWS / "quality-gates.yml").read_text(encoding="utf-8")

    assert "uv export --frozen --all-packages --all-extras --no-dev" in workflow
    assert "uvx --from pip-audit==2.10.1 pip-audit" in workflow


def test_privileged_publish_job_only_downloads_verified_artifacts() -> None:
    jobs = _workflow("publish.yml")["jobs"]
    verify = jobs["verify-package"]
    publish = jobs["publish-package"]
    assert "verify-package" in publish["needs"]
    assert "id-token" not in verify["permissions"]
    assert publish["permissions"]["id-token"] == "write"
    checks = verify["steps"][0]["run"]
    assert "event=push&branch=main&head_sha=$GITHUB_SHA" in checks
    assert "quality-gates test contract images" in checks
    main_wheels = _workflow("test.yml")["jobs"]["build-wheels"]["steps"][-1]
    assert "github.event_name == 'push'" in main_wheels["if"]
    assert "refs/heads/main" in main_wheels["if"]
    download = next(step for step in verify["steps"] if step.get("id") == "wheels")
    assert download["with"]["run-id"] == "${{ steps.checks.outputs.test_run_id }}"
    assert download["with"]["name"] == main_wheels["with"]["name"]
    assert "check_release_dist.py" in verify["steps"][-2]["run"]
    assert "check_package_install.py" in verify["steps"][-2]["run"]
    assert verify["steps"][-1]["with"]["retention-days"] >= 31
    assert publish["steps"][0]["uses"].startswith("actions/download-artifact@")
    assert publish["steps"][0]["with"]["name"] == verify["steps"][-1]["with"]["name"]
    assert not any("checkout@" in step.get("uses", "") for step in publish["steps"])


def test_release_docs_wait_for_the_verified_package_to_publish() -> None:
    triggers = _workflow("docs-dispatch.yml")[True]
    assert set(triggers) == {"push", "workflow_dispatch", "workflow_call"}
    caller = _workflow("publish.yml")["jobs"]["release-docs"]
    assert set(caller["secrets"]) == set(triggers["workflow_call"]["secrets"])
    assert caller["uses"] == "./.github/workflows/docs-dispatch.yml"
    assert "publish-package" in caller["needs"]
    assert caller["if"] == "needs.determine-package.outputs.package == 'harborrag'"


def test_ocr_marker_only_advances_after_a_complete_delta_run_on_main() -> None:
    workflow = _workflow("ocr-sweep.yml")
    assert set(workflow[True]) == {"schedule", "workflow_dispatch"}
    assert "secrets." not in str(workflow["jobs"]["plan"])
    steps = workflow["jobs"]["sweep"]["steps"]
    marker = next(step for step in steps if "git tag -f" in step.get("run", ""))
    assert marker["if"] == (
        "env.MODE == 'delta' && github.ref == 'refs/heads/main' "
        "&& steps.coverage.outputs.complete == 'true'"
    )


def test_only_trusted_automation_uses_secrets() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = _workflow(path.name)
        events = workflow[True]
        assert "pull_request_target" not in events
        if "pull_request" in events:
            assert "secrets." not in path.read_text(encoding="utf-8")
            assert workflow["permissions"] == {"contents": "read"}
    providers = _workflow("extended.yml")["jobs"]["providers"]
    assert "refs/heads/main" in providers["if"]
    assert "ENABLE_PROVIDER_SMOKE" in providers["if"]


def test_workspace_sync_checks_the_committed_lockfile() -> None:
    setup = (ROOT / ".github/actions/setup-uv/action.yml").read_text()
    assert "uv lock --check" in setup
    assert "uv sync --locked" in setup
    for path in WORKFLOWS.glob("*.yml"):
        for line in path.read_text().splitlines():
            if "uv sync " in line:
                assert "uv sync --locked" in line, path


def test_postgres_services_use_disposable_credentials(tmp_path: Path) -> None:
    jobs = _workflow("test.yml")["jobs"]
    plan = jobs["plan"]
    generate = next(step["run"] for step in plan["steps"] if step.get("id") == "database")
    assert plan["outputs"]["postgres_password"] == "${{ steps.database.outputs.password }}"
    output = tmp_path / "outputs"
    for _ in range(2):
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", generate],
            cwd=tmp_path,
            env={"GITHUB_OUTPUT": str(output)},
            check=True,
        )
    passwords = output.read_text().splitlines()
    assert len(set(passwords)) == 2
    assert all(re.fullmatch(r"password=[a-f0-9]{48}", line) for line in passwords)
    for name in ("test-integration", "acl-gates"):
        job = jobs[name]
        service = job["services"]["postgres"]
        assert service["ports"] == ["127.0.0.1:5432:5432"]
        assert service["env"]["POSTGRES_PASSWORD"] == "${{ needs.plan.outputs.postgres_password }}"
        assert "needs.plan.outputs.postgres_password" in str(job.get("env", {})) + str(job["steps"])
