"""Static release configuration shared by the release modules."""

from pathlib import Path
from typing import TypedDict


class PackageConfig(TypedDict):
    """Repository location and release policy for one workspace project."""

    path: str
    pyproject: str
    create_release: bool


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PRIMARY_PACKAGE = "harborrag"

# The two published distributions, in publish order: the MCP server pins the
# product wheel exactly, so ``harborrag`` must reach the index first.
# get_packages_for_release() still creates the ``harborrag`` GitHub release last,
# so it is the latest release displayed on GitHub and the one publish.yml runs on.
PACKAGES: dict[str, PackageConfig] = {
    PRIMARY_PACKAGE: {
        "path": ".",
        "pyproject": "pyproject.toml",
        "create_release": True,
    },
    "harborrag-mcp-server": {
        "path": "packages/harborrag-mcp-server",
        "pyproject": "packages/harborrag-mcp-server/pyproject.toml",
        "create_release": True,
    },
}


def repository_path(relative_path: str) -> Path:
    """Resolve a repository-relative release path without depending on cwd."""

    return REPOSITORY_ROOT / relative_path


def release_tag(package_name: str, version: str) -> str:
    """Return the Git tag for one package release: ``<package-name>-v<version>``.

    CI workflows and the website match this convention by pattern, so tests
    assert those copies against this function.
    """

    return f"{package_name}-v{version}"


def release_name(package_name: str, version: str) -> str:
    """Return the public GitHub release title for one package release."""

    return f"{package_name} v{version}"
