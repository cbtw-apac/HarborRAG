"""Plan pull-request checks using only the checkout and the Python standard library."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STACKED = ("feat/", "feature/", "fix/", "bugfix/", "chore/", "docs/", "HARBORRAG-")
SENSITIVE = re.compile(
    r"acl|access|auth|secur|permission|migrat|secret|conftest|tenant|canary|policy|rls", re.I
)
# These modules wire up authorization without naming it in their paths.
ACCESS_ENTRY_POINTS = {
    "packages/harborrag-app/src/harborrag_app/api/router.py",
    "packages/harborrag-app/src/harborrag_app/api/dependencies.py",
    "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/api_keys.py",
    "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/callers.py",
    "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/explorer/__init__.py",
    "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/failures.py",
    "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/http.py",
    "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/key_checks.py",
    "packages/harborrag-mcp-server/src/harborrag_mcp_server/server/server.py",
}
STATUS_KEYS = {
    "build-wheels": "installed_wheels_status",
    "test-packages": "packages_status",
    "test-integration": "integration_status",
    "coverage-gate": "coverage_status",
    "test-website": "website_status",
    "acl-gates": "acl_gates_status",
}


def packages() -> set[str]:
    """Discover the distributions whose tests run in the package matrix."""
    names = {path.parent.name for path in ROOT.glob("packages/*/pyproject.toml")}
    if not names or any(not re.fullmatch(r"harborrag(?:-[a-z0-9]+)*", name) for name in names):
        raise ValueError("Expected HarborRAG distribution directories")
    return names


def downstream(changed: set[str]) -> set[str]:
    """Include consumers of each workspace distribution, including optional extras."""
    selected = changed.copy()
    workspace = packages()
    dependencies = {}
    with (ROOT / "uv.lock").open("rb") as lock:
        distributions = tomllib.load(lock)["package"]
    for distribution in distributions:
        name = distribution["name"]
        if name not in workspace:
            continue
        requirements = list(distribution.get("dependencies", []))
        for extra in distribution.get("optional-dependencies", {}).values():
            requirements.extend(extra)
        dependencies[name] = {req["name"] for req in requirements}
    if dependencies.keys() != workspace:
        return workspace
    while consumers := {
        pkg for pkg, deps in dependencies.items() if pkg not in selected and deps & selected
    }:
        selected.update(consumers)
    return selected


def tooling(path: str) -> bool:
    """Identify changes tested by the website, quality or client jobs."""
    return path.startswith(("docs/", "website/", "clients/typescript/")) or path in {
        "README.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
    }


def build_images(paths: list[str]) -> list[str]:
    """Select Dockerfile changes individually and rebuild all images for shared inputs."""
    all_images = ["api", "cli", "mcp", "page-reader", "temporal-worker"]
    if not paths:
        return all_images
    selected: set[str] = set()
    for path in paths:
        if (tooling(path) and path != "README.md") or path.startswith(("tests/", "scripts/")):
            continue
        if re.fullmatch(r"packages/[^/]+/tests/.+", path):
            continue  # .dockerignore excludes every tests/ directory.
        # Workspace manifests and __init__.py stubs are copied even for unused layers.
        if not path.endswith("/__init__.py"):
            if path.startswith("packages/harborrag-app/src/"):
                selected.update(("api", "cli"))
                continue
            if path.startswith("packages/harborrag-mcp-server/src/"):
                selected.add("mcp")
                continue
        image = path.removeprefix("deploy/docker/Dockerfile.")
        image = re.sub(r"deploy/page-reader/.+", "page-reader", image)
        if path == "deploy/docker/Dockerfile.mcp-ui":
            selected.add("mcp")
        elif image != path and image in all_images:
            selected.add(image)
        else:
            return all_images
    return sorted(selected)


def scope(
    base: str, paths: list[str], *, draft: bool = False, queued: bool = False
) -> tuple[str, set[str]]:
    """Narrow only drafts, stacked PRs and development branches with a required merge queue."""
    workspace = packages()
    if not (draft or base.startswith(STACKED) or (base.startswith("dev/") and queued)):
        return "full", workspace

    # Drafts cannot merge. Check all packages on shared or unknown inputs, without
    # starting live services. Ready PRs and merge groups re-evaluate the current SHA.
    fallback = ("draft" if draft else "full", workspace)
    if not paths:
        return fallback
    changed = set()
    for path in paths:
        if path in ACCESS_ENTRY_POINTS:
            return fallback
        if tooling(path):
            continue
        match = re.fullmatch(r"packages/([^/]+)/(?:src|tests)/.+", path)
        if not match or match[1] not in workspace or SENSITIVE.search(path):
            return fallback
        changed.add(match[1])
    if not changed:
        return "tooling", set()
    selected = downstream(changed)
    if draft or selected == workspace:
        return ("draft" if draft else "full"), selected
    integration = any(
        next((ROOT / "packages" / name / "tests").rglob("integration"), None) for name in selected
    )
    return ("integration" if integration else "affected"), selected


def expected_results(kind: str) -> dict[str, str]:
    """Define the exact successful job outcomes for each test scope."""
    if kind not in {"full", "integration", "affected", "draft", "tooling"}:
        raise ValueError("Missing or invalid CI scope")
    return {
        "plan": "success",
        "build-wheels": "success" if kind == "full" else "skipped",
        "test-website": "success",
        "test-packages": "skipped" if kind == "tooling" else "success",
        "test-integration": "success" if kind in {"full", "integration"} else "skipped",
        "acl-gates": "success" if kind == "full" else "skipped",
        "coverage-gate": "success" if kind == "full" else "skipped",
    }


def changed_files(base_sha: str) -> list[str]:
    """Compare the PR merge tree to its first parent, preserving both sides of renames."""
    if not base_sha:
        return []
    result = subprocess.run(
        ["git", "diff", "--name-only", "-z", "--no-renames", base_sha, "HEAD", "--"],
        check=False,
        capture_output=True,
    )
    if result.returncode:
        return []
    return [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]


def queue_enforced(path: str) -> bool:
    """Only active branch rules requiring both a queue and Test Summary allow deferral."""
    if not path:
        return False
    try:
        rules = json.loads(Path(path).read_text(encoding="utf-8"))
        checks = {
            check["context"]
            for rule in rules
            if rule["type"] == "required_status_checks"
            for check in rule["parameters"]["required_status_checks"]
        }
        return "Test Summary" in checks and any(rule["type"] == "merge_queue" for rule in rules)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def main() -> None:
    """Only PRs can request a reduced matrix. The merge queue tests the whole merge group."""
    pr = os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
    base = os.environ.get("GITHUB_BASE_REF", "") if pr else ""
    paths = changed_files(os.environ.get("BASE_SHA", "")) if pr else []
    kind, selected = scope(
        base,
        paths,
        draft=pr and os.environ.get("PR_DRAFT") == "true",
        queued=queue_enforced(os.environ.get("BRANCH_RULES", "")),
    )
    print(f"scope={kind}")
    print(f"packages={json.dumps(sorted(selected))}")
    print(f"images={json.dumps(build_images(paths))}")


if __name__ == "__main__":
    main()
