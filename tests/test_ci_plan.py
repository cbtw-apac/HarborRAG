"""Regression tests for GitHub Actions scope and required job results."""

import json
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest
import yaml
from scripts import ci_plan

pytestmark = [pytest.mark.unit, pytest.mark.workflow]
ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


@pytest.mark.parametrize("base", ["main", "dev/v2.1.0", "release/v2/rc", "develop", "unknown", ""])
def test_landing_branches_and_unknown_targets_always_run_full_suite(base: str) -> None:
    assert ci_plan.scope(base, ["docs/guide.md"]) == ("full", ci_plan.packages())


@pytest.mark.parametrize(
    "path",
    [
        "uv.lock",
        "conftest.py",
        ".github/actions/a/action.yml",
        "packages/harborrag-core/src/foo.py",
        "packages/other/src/a.py",
        "packages/harborrag-app/pyproject.toml",
        "packages/harborrag-app/tests/conftest.py",
        "packages/harborrag-app/src/auth/check.py",
        "packages/harborrag-adapters/src/migrations/123.py",
    ],
)
def test_shared_and_sensitive_changes_force_full_suite(path: str) -> None:
    assert ci_plan.scope("feat/base", ["docs/file.md", path])[0] == "full"


def test_stacked_pr_includes_transitive_dependents_and_optional_dependencies() -> None:
    kind, selected = ci_plan.scope("fix/base", ["packages/harborrag-engine/src/a.py"])
    assert kind == "integration"
    assert selected == {
        "harborrag-engine",
        "harborrag-app",
        "harborrag-runtime",
        "harborrag-mcp-server",
        "harborrag",
    }
    assert ci_plan.scope("feat/base", ["packages/harborrag-mcp-server/tests/test_a.py"])[1] == {
        "harborrag-mcp-server",
        "harborrag",
    }


def test_only_known_non_python_inputs_can_omit_packages() -> None:
    assert ci_plan.scope("feat/base", ["docs/file.md", "clients/typescript/package.json"]) == (
        "tooling",
        set(),
    )
    assert ci_plan.scope("feat/base", [])[0] == "full"
    assert ci_plan.scope("feat/base", ["docs/file.md", "new/unknown"])[0] == "full"


def test_images_cover_inputs_and_unknown_changes() -> None:
    for path in (
        "README.md",
        "packages/harborrag/README.md",
        ".github/actions/plan/action.yml",
        "uv.lock",
        "new",
    ):
        assert ci_plan.build_images([path])
    assert not ci_plan.build_images(["docs/page.md", "CHANGELOG.md"])
    assert ci_plan.build_images([])


def test_summaries_only_accept_planned_skips() -> None:
    jobs = yaml.safe_load((WORKFLOWS / "test.yml").read_text())["jobs"]
    for scope in ("full", "integration", "affected", "draft", "tooling"):
        expected = ci_plan.expected_results(scope)
        assert set(expected) == set(jobs) - {"test-summary"}
        assert expected["plan"] == expected["test-website"] == "success"
        if scope == "full":
            assert set(expected.values()) == {"success"}
        assert (expected["test-packages"] == "success") == (scope != "tooling")
        assert (expected["test-integration"] == "success") == (scope in {"full", "integration"})
        assert (expected["build-wheels"] == "success") == (scope == "full")
        assert (expected["acl-gates"] == "success") == (scope == "full")
        assert (expected["coverage-gate"] == "success") == (scope == "full")
    with pytest.raises(ValueError):
        ci_plan.expected_results("")


def test_protected_branches_run_all_required_workflows() -> None:
    for filename in ["quality-gates", "images", "test", "contract"]:
        events = yaml.safe_load((WORKFLOWS / f"{filename}.yml").read_text())[True]
        assert set(events["push"]["branches"]) == {"main", "dev/**", "release/**"}
        assert "pull_request" in events
        assert "paths" not in (events["pull_request"] or {})
        assert "pull_request_target" not in events


def test_dockerfile_only_changes_build_just_the_affected_images() -> None:
    assert ci_plan.build_images(
        ["deploy/docker/Dockerfile.api", "deploy/docker/Dockerfile.mcp-ui"]
    ) == ["api", "mcp"]
    assert ci_plan.build_images(
        ["deploy/docker/Dockerfile.page-reader", "deploy/page-reader/myna_reader.py"]
    ) == ["page-reader"]
    assert ci_plan.build_images(["packages/harborrag-core/src/a.py"]) == [
        "api",
        "cli",
        "mcp",
        "page-reader",
        "temporal-worker",
    ]


def test_draft_checks_dependents_and_defers_live_services_until_ready() -> None:
    paths = ["packages/harborrag-app/src/harborrag_app/cli/main.py"]
    branch = "dev/v2.1.0"
    kind, matrix = ci_plan.scope(branch, paths, draft=True)
    assert kind == "draft"
    assert "harborrag-app" in matrix and "harborrag" in matrix
    assert "harborrag-core" not in matrix
    assert ci_plan.scope(branch, paths) == ("full", ci_plan.packages())
    assert ci_plan.scope(branch, ["uv.lock"], draft=True) == ("draft", ci_plan.packages())
    assert ci_plan.scope(branch, ["docs/a.md"], draft=True) == ("tooling", set())


@pytest.mark.parametrize(
    ("event", "base", "expected"),
    [
        ("pull_request", "dev/v2.1.0", "affected"),
        ("pull_request", "other", "full"),
        ("pull_request", "main", "full"),
        ("pull_request", "release/v2", "full"),
        ("merge_group", "dev/v2.1.0", "full"),
        ("push", "dev/v2.1.0", "full"),
        ("workflow_dispatch", "dev/v2.1.0", "full"),
    ],
)
def test_only_queued_dev_targets_can_defer_full_checks(
    event: str,
    base: str,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_BASE_REF", base)
    monkeypatch.setenv("PR_DRAFT", "false" if event == "pull_request" else "true")
    monkeypatch.setattr(ci_plan, "queue_enforced", lambda path: True)
    monkeypatch.setattr(ci_plan, "changed_files", lambda sha: ["packages/harborrag-app/src/a.py"])
    ci_plan.main()
    output = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert output["scope"] == expected
    if expected == "full":
        assert json.loads(output["packages"]) == sorted(ci_plan.packages())
    if event != "pull_request":
        assert json.loads(output["images"]) == ci_plan.build_images([])


def test_queue_keeps_strict_checks_for_sensitive_changes_and_failed_diffs() -> None:
    for paths in ([], ["uv.lock"], ["packages/harborrag-app/src/auth.py"]):
        assert ci_plan.scope("dev/v2", paths, queued=True) == ("full", ci_plan.packages())
    assert ci_plan.scope("dev/v2", ["docs/a.md"], queued=True) == ("tooling", set())
    assert (
        ci_plan.scope("dev/v2", ["packages/harborrag-engine/src/x.py"], queued=True)[0]
        == "integration"
    )


def test_image_selection_matches_docker_inputs() -> None:
    assert ci_plan.build_images(["packages/harborrag-app/src/main.py"]) == ["api", "cli"]
    assert ci_plan.build_images(["packages/harborrag-mcp-server/src/main.py"]) == ["mcp"]
    assert (
        ci_plan.build_images(["packages/harborrag-app/tests/test_app.py", "tests/test_ci.py"]) == []
    )
    assert ci_plan.build_images(
        ["packages/harborrag-app/src/harborrag_app/__init__.py"]
    ) == ci_plan.build_images([])
    assert "**/tests/" in (ROOT / ".dockerignore").read_text()
    images = yaml.safe_load((WORKFLOWS / "images.yml").read_text())["jobs"]["images"]
    steps = [s for s in images["steps"] if s.get("uses") == "./.github/actions/check-image"]
    assert [step["with"]["image"] for step in steps] == ci_plan.build_images([])


def test_frequent_pr_updates_cancel_old_work_and_gate_the_queued_commit() -> None:
    for name in ("test", "images", "quality-gates", "contract"):
        workflow = yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text())
        assert workflow[True]["merge_group"]["types"] == ["checks_requested"]
        triggers = workflow[True]["pull_request"]["types"]
        assert {"ready_for_review", "converted_to_draft", "synchronize"} <= set(triggers)
        concurrency = workflow["concurrency"]
        assert "github.event.pull_request.number" in concurrency["group"]
        assert "refs/heads/dev/" in concurrency["group"]
        assert "refs/heads/dev/" in concurrency["cancel-in-progress"]
        assert "github.event_name == 'pull_request'" in concurrency["cancel-in-progress"]
        assert "refs/heads/main" not in concurrency["cancel-in-progress"]


@pytest.mark.parametrize("name", ["test", "images", "quality-gates", "contract"])
def test_description_edits_start_no_checks_and_reopening_starts_all(name: str) -> None:
    """GitHub sends ``edited`` for each title, description or target branch change.

    Reopening is how a pull request gets checked against a new target without a commit.
    """
    workflow = yaml.safe_load((WORKFLOWS / f"{name}.yml").read_text())
    triggers = workflow[True]["pull_request"]["types"]

    assert "edited" not in triggers
    assert "reopened" in triggers


def test_merge_groups_compare_the_queue_base_without_pr_label_waivers() -> None:
    job = yaml.safe_load((WORKFLOWS / "contract.yml").read_text())["jobs"]["contract"]
    steps = {step.get("name"): step for step in job["steps"]}
    export = steps["Export OpenAPI (base)"]
    assert "github.event.merge_group.base_sha" in export["env"]["BASE_SHA"]
    assert "github.event_name == 'merge_group'" in export["if"]
    assert steps["Breaking-change gate (oasdiff)"]["if"].startswith(
        "github.event_name == 'merge_group' ||"
    )


def test_pull_request_contract_base_is_in_the_shallow_checkout(tmp_path: Path) -> None:
    """The base worktree opens at the workflow's depth after the base branch moved on.

    Kills the mutant where the base is the event's ``base.sha``, which a depth 2 checkout
    of the merge commit does not hold once the base branch has a newer commit.
    """
    job = yaml.safe_load((WORKFLOWS / "contract.yml").read_text())["jobs"]["contract"]
    steps = {step.get("name"): step for step in job["steps"]}
    depth = "${{ github.event_name == 'merge_group' && '0' || '2' }}"
    assert steps["Checkout"]["with"]["fetch-depth"] == depth
    assert "ref" not in steps["Checkout"]["with"]
    base = steps["Export OpenAPI (base)"]["env"]["BASE_SHA"]
    assert base.startswith("${{ github.event_name == 'pull_request' && 'HEAD^1' || ")

    def git(directory: Path, *arguments: str) -> str:
        identity = ("-c", "user.name=Example", "-c", "user.email=example@example.com")
        command = ["git", "-C", str(directory), *identity, *arguments]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    origin, checkout, worktree = (tmp_path / name for name in ("origin", "checkout", "base"))
    origin.mkdir()
    git(origin, "init", "--quiet", "--initial-branch=base")
    git(origin, "commit", "--quiet", "--allow-empty", "-m", "event base.sha")
    stale = git(origin, "rev-parse", "HEAD")
    git(origin, "switch", "--quiet", "-c", "feature")
    git(origin, "commit", "--quiet", "--allow-empty", "-m", "change")
    git(origin, "switch", "--quiet", "base")
    git(origin, "commit", "--quiet", "--allow-empty", "-m", "newer base")
    newest = git(origin, "rev-parse", "HEAD")
    git(origin, "merge", "--quiet", "--no-ff", "-m", "merge", "feature")
    git(tmp_path, "clone", "--quiet", "--depth", "2", f"file://{origin}", str(checkout))

    git(checkout, "worktree", "add", "--quiet", "--detach", str(worktree), "HEAD^1")

    assert git(worktree, "rev-parse", "HEAD") == newest
    with pytest.raises(subprocess.CalledProcessError):
        git(checkout, "cat-file", "-e", stale)


def test_acl_and_default_suites_are_disjoint_on_full_runs() -> None:
    jobs = yaml.safe_load((WORKFLOWS / "test.yml").read_text())["jobs"]
    for job in ("test-packages", "test-website", "test-integration"):
        assert "not acl" in str(jobs[job]["steps"])
    assert jobs["acl-gates"]["if"] == "needs.plan.outputs.scope == 'full'"
    assert "Draft tests" in jobs["test-summary"]["name"]
    assert "Test Summary" in jobs["test-summary"]["name"]
    assert "harborrag-app-api" not in str(jobs["test-packages"])


def test_only_defer_with_both_active_rules(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    queue = {"type": "merge_queue"}
    checks = {
        "type": "required_status_checks",
        "parameters": {"required_status_checks": [{"context": "Test Summary"}]},
    }
    assert not ci_plan.queue_enforced("")
    assert not ci_plan.queue_enforced(str(path))
    for rules in ([], [queue], [checks], [queue, {"type": "required_status_checks"}]):
        path.write_text(json.dumps(rules))
        assert not ci_plan.queue_enforced(str(path))
    path.write_text("incomplete")
    assert not ci_plan.queue_enforced(str(path))
    path.write_text(json.dumps([queue, checks]))
    assert ci_plan.queue_enforced(str(path))
    checks["parameters"]["required_status_checks"][0]["context"] = "Other"
    path.write_text(json.dumps([queue, checks]))
    assert not ci_plan.queue_enforced(str(path))


@pytest.mark.parametrize(
    "path",
    [
        "packages/harborrag-app/src/harborrag_app/api/router.py",
        "packages/harborrag-app/src/harborrag_app/api/dependencies.py",
        "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/api_keys.py",
        "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/callers.py",
        "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/explorer/__init__.py",
        "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/failures.py",
        "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/http.py",
        "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/key_checks.py",
        "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/server.py",
    ],
)
def test_access_entry_points_cannot_skip_strict_checks(path: str) -> None:
    assert (ROOT / path).is_file()
    for branch in ("feat/base", "dev/v2.1.0"):
        assert ci_plan.scope(branch, [path], queued=True) == ("full", ci_plan.packages())
        assert ci_plan.scope(branch, [path], draft=True) == ("draft", ci_plan.packages())


@pytest.mark.parametrize("outputs", [None, {}, {"scope": "unknown"}])
def test_failed_plan_still_publishes_failure_status(tmp_path: Path, outputs: dict | None) -> None:
    plan = {"result": "failure"}
    if outputs is not None:
        plan["outputs"] = outputs
    summary = tmp_path / "summary"
    result = subprocess.run(
        [sys.executable, "-m", "scripts.ci_summary"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(ROOT),
            "JOB_RESULTS": json.dumps({"plan": plan}),
            "GITHUB_RUN_ID": "1",
            "GITHUB_SHA": "abc",
            "GITHUB_REF_NAME": "main",
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        check=False,
    )
    assert result.returncode == 1
    status = json.loads((tmp_path / "test-results/status.json").read_text())
    assert status["overall_status"] == "failure"
    assert status["installed_wheels_status"] == "skipped"
    assert "plan: failure" in summary.read_text()


@pytest.mark.parametrize("scope", ["full", "draft", "affected", "integration", "tooling"])
def test_root_acl_cases_only_move_to_the_strict_shard_on_full_runs(
    tmp_path: Path, scope: str
) -> None:
    website = yaml.safe_load((WORKFLOWS / "test.yml").read_text())["jobs"]["test-website"]
    step = next(s for s in website["steps"] if "pytest tests/" in s.get("run", ""))
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_markers.py").write_text(
        "import pytest\n"
        "def test_regular(): pass\n"
        "@pytest.mark.acl\ndef test_acl(): pass\n"
        "@pytest.mark.integration\ndef test_live(): assert False\n"
        "@pytest.mark.e2e\ndef test_e2e(): assert False\n"
        "@pytest.mark.smoke\ndef test_smoke(): assert False\n"
    )
    script = step["run"].replace("uv run --no-sync python", '"$PYTHON"')
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "SCOPE": scope,
            "PYTHON": sys.executable,
            "GITHUB_WORKSPACE": str(tmp_path),
            "COVERAGE_FILE": str(tmp_path / ".coverage"),
        },
        check=True,
    )
    cases = ElementTree.parse(tmp_path / "junit/website.xml").iter("testcase")
    assert {case.attrib["name"] for case in cases} == (
        {"test_regular"} if scope == "full" else {"test_regular", "test_acl"}
    )
    assert website["needs"] == "plan"
    assert step["env"]["SCOPE"] == "${{ needs.plan.outputs.scope }}"
