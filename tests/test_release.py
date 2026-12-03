"""Regression tests for the coordinated HarborRAG release command."""

from __future__ import annotations

import json
import logging
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest
import release
from click.testing import CliRunner
from release_support import checks, cli, config, metadata, versions
from release_support.cli import release as release_command
from release_support.config import PRIMARY_PACKAGE

ROOT = Path(__file__).resolve().parents[1]
CURRENT_VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
    "version"
]
PUBLIC_PACKAGES = {"harborrag", "harborrag-mcp-server"}


@pytest.fixture(autouse=True)
def no_repository_dotenv(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, bool]]:
    """Keep a developer's repository .env out of in-process CLI runs.

    ``release()`` loads it into ``os.environ``, which CliRunner does not
    restore, so its values would leak into every later test.
    """

    loaded: list[tuple[Path, bool]] = []
    monkeypatch.setattr(cli, "load_dotenv", lambda path, override: loaded.append((path, override)))
    return loaded


@pytest.fixture(autouse=True)
def restore_root_logging() -> Iterator[None]:
    """Undo the root logging an in-process CLI run configures.

    ``release()`` calls ``logging.basicConfig(level=INFO, force=True)``, as a process entry
    point does. Left in place, every later test in the worker records third-party INFO logs,
    such as Alembic's migration lines, and tests that read ``caplog.records`` see them.
    """

    root = logging.getLogger()
    level, handlers = root.level, root.handlers[:]
    yield
    root.setLevel(level)
    root.handlers[:] = handlers


def test_release_cli_loads_the_repository_dotenv_without_overriding(
    no_repository_dotenv: list[tuple[Path, bool]],
) -> None:
    result = CliRunner().invoke(release_command, ["--sync-versions", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert no_repository_dotenv == [(config.REPOSITORY_ROOT / ".env", False)]


def test_release_script_exposes_the_click_command() -> None:
    """The documented ``python release.py`` entry point must stay the CLI."""

    assert release.release is release_command


def test_release_entrypoint_loads_the_current_workspace() -> None:
    assert list(config.PACKAGES) == ["harborrag", "harborrag-mcp-server"]
    assert config.PACKAGES["harborrag"]["pyproject"] == "pyproject.toml"
    assert versions.get_current_version() == CURRENT_VERSION
    assert set(versions.get_all_package_versions().values()) == {CURRENT_VERSION}

    ordered = versions.get_packages_for_release()
    assert set(ordered) == PUBLIC_PACKAGES
    assert ordered[-1] == PRIMARY_PACKAGE


def test_release_rewrites_the_mcp_servers_product_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "packages" / "harborrag-mcp-server").mkdir(parents=True)
    for relative in ("pyproject.toml", "packages/harborrag-mcp-server/pyproject.toml"):
        (tmp_path / relative).write_text((ROOT / relative).read_text(encoding="utf-8"), "utf-8")
    monkeypatch.setattr(config, "repository_path", lambda relative: tmp_path / relative)

    versions.update_all_internal_dependencies_versions("9.9.9")

    mcp = tomllib.loads(
        (tmp_path / "packages/harborrag-mcp-server/pyproject.toml").read_text(encoding="utf-8")
    )["project"]
    assert "harborrag==9.9.9" in mcp["dependencies"]
    assert mcp["optional-dependencies"]["reader"] == ["harborrag[reader]==9.9.9"]
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == (
        ROOT / "pyproject.toml"
    ).read_text(encoding="utf-8")


def test_publish_workflow_uploads_the_product_wheel_before_the_mcp_server() -> None:
    text = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    assert text.index("dist/harborrag-") < text.index("dist/harborrag_mcp_server-")
    assert "workflow_dispatch" in text
    assert text.count("skip-existing: true") == 2


def test_release_cli_help_and_dry_sync_are_non_mutating() -> None:
    runner = CliRunner()
    help_result = runner.invoke(release_command, ["--help"])
    assert help_result.exit_code == 0
    assert "--sync-versions" in help_result.output
    assert "--publish" in help_result.output
    assert "--development-status" in help_result.output

    sync_result = runner.invoke(release_command, ["--sync-versions", "--dry-run"])
    assert sync_result.exit_code == 0, sync_result.output
    assert f"Synchronizing workspace projects to {CURRENT_VERSION}" in sync_result.output


def test_release_cli_preparation_dry_run_never_publishes() -> None:
    candidate = versions.calculate_new_version(CURRENT_VERSION, 3)
    result = CliRunner().invoke(
        release_command,
        ["--dry-run", "--bump", "patch"],
        input="y\n",
    )

    assert result.exit_code == 0, result.output
    assert f"Prepare coordinated release: {CURRENT_VERSION} → {candidate}" in result.output
    assert "Future package tags" in result.output
    assert "Published HarborRAG" not in result.output


def test_release_cli_publish_mode_uses_the_reviewed_current_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "assert_release_files_exist", lambda: None)
    monkeypatch.setattr(cli, "_run_initial_checks", lambda _dry_run: {"ready": True})
    monkeypatch.setattr(cli, "get_all_package_versions", dict)
    monkeypatch.setattr(cli, "get_current_version", lambda: "2.1.0")
    monkeypatch.setattr(cli, "check_changelog_updated", lambda _version, _dry_run: True)
    monkeypatch.setattr(
        cli,
        "check_release_tags_absent",
        lambda _packages, _version, _dry_run: True,
    )

    result = CliRunner().invoke(release_command, ["--publish", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "harborrag-v2.1.0" in result.output
    assert "Prepare coordinated release" not in result.output


@pytest.mark.parametrize(
    ("current", "bump", "expected"),
    [
        ("2.0.0", 1, "3.0.0"),
        ("2.0.0", 2, "2.1.0"),
        ("2.0.0", 3, "2.0.1"),
        ("2.0.0", 4, "2.0.1b1"),
        ("2.0.0b1", 4, "2.0.0b2"),
        ("2.0.0rc1", 3, "2.0.0"),
    ],
)
def test_calculate_new_version(current: str, bump: int, expected: str) -> None:
    assert versions.calculate_new_version(current, bump) == expected


def test_calculate_new_version_validates_explicit_versions() -> None:
    assert versions.calculate_new_version("2.0.0", 5, "2.1.0rc1") == "2.1.0rc1"
    with pytest.raises(ValueError, match="Custom version"):
        versions.calculate_new_version("2.0.0", 5, "release-next")
    with pytest.raises(ValueError, match="Unknown bump"):
        versions.calculate_new_version("2.0.0", 9)


@pytest.mark.parametrize(
    ("friendly", "canonical"),
    [
        ("2.0.0-alpha", "2.0.0a1"),
        ("2.0.0-alpha.2", "2.0.0a2"),
        ("2.0.0-beta", "2.0.0b1"),
        ("2.0.0-beta.3", "2.0.0b3"),
        ("2.0.0-rc", "2.0.0rc1"),
        ("2.0.0-rc.4", "2.0.0rc4"),
    ],
)
def test_calculate_new_version_normalizes_friendly_prerelease_aliases(
    friendly: str, canonical: str
) -> None:
    assert versions.calculate_new_version("1.0.3", 5, friendly) == canonical


def test_publish_dry_run_exits_nonzero_when_a_gate_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "assert_release_files_exist", lambda: None)
    monkeypatch.setattr(cli, "_run_initial_checks", lambda _dry_run: {"ready": False})
    monkeypatch.setattr(cli, "get_all_package_versions", dict)
    monkeypatch.setattr(cli, "get_current_version", lambda: "2.0.0a1")
    monkeypatch.setattr(cli, "check_changelog_updated", lambda _version, _dry_run: True)
    monkeypatch.setattr(
        cli,
        "check_release_tags_absent",
        lambda _packages, _version, _dry_run: True,
    )

    result = CliRunner().invoke(release_command, ["--publish", "--dry-run"])

    assert result.exit_code == 1
    assert "❌ ready" in result.output


@pytest.mark.parametrize(
    ("python_version", "typescript_version"),
    [
        ("2.0.0", "2.0.0"),
        ("2.0.0a1", "2.0.0-alpha.1"),
        ("2.0.0b2", "2.0.0-beta.2"),
        ("2.0.0rc3", "2.0.0-rc.3"),
    ],
)
def test_python_release_versions_map_to_npm_semver(
    python_version: str, typescript_version: str
) -> None:
    assert metadata.python_version_to_semver(python_version) == typescript_version


def test_typescript_release_metadata_uses_npm_semver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_json = tmp_path / "package.json"
    package_json.write_text('{"name": "client", "version": "2.0.0"}\n', encoding="utf-8")
    monkeypatch.setattr(metadata, "TYPESCRIPT_PACKAGE", package_json)

    metadata.update_typescript_version("2.0.0a1")

    assert '"version": "2.0.0-alpha.1"' in package_json.read_text(encoding="utf-8")


def _write_package_lock(path: Path, version: str) -> None:
    payload = {
        "name": "client",
        "version": version,
        "lockfileVersion": 3,
        "packages": {
            "": {"name": "client", "version": version},
            "node_modules/dep": {"version": "1.0.0"},
        },
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def test_typescript_lock_versions_follow_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_json = tmp_path / "package.json"
    package_json.write_text('{"name": "client", "version": "2.0.0"}\n', encoding="utf-8")
    _write_package_lock(tmp_path / "package-lock.json", "2.0.0")
    monkeypatch.setattr(metadata, "TYPESCRIPT_PACKAGE", package_json)

    metadata.update_typescript_version("2.0.0a1")

    lock = json.loads((tmp_path / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["version"] == "2.0.0-alpha.1"
    assert lock["packages"][""]["version"] == "2.0.0-alpha.1"
    assert lock["packages"]["node_modules/dep"]["version"] == "1.0.0"


def test_stale_typescript_lock_is_repaired_when_the_package_already_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_json = tmp_path / "package.json"
    package_json.write_text('{"name": "client", "version": "2.0.0-alpha.1"}\n', encoding="utf-8")
    _write_package_lock(tmp_path / "package-lock.json", "2.0.0")
    monkeypatch.setattr(metadata, "TYPESCRIPT_PACKAGE", package_json)

    metadata.update_typescript_version("2.0.0a1")

    lock = json.loads((tmp_path / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["version"] == lock["packages"][""]["version"] == "2.0.0-alpha.1"


def test_typescript_lock_dry_run_leaves_the_file_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_json = tmp_path / "package.json"
    package_json.write_text('{"name": "client", "version": "2.0.0"}\n', encoding="utf-8")
    lock_path = tmp_path / "package-lock.json"
    _write_package_lock(lock_path, "2.0.0")
    before = lock_path.read_text(encoding="utf-8")
    monkeypatch.setattr(metadata, "TYPESCRIPT_PACKAGE", package_json)

    metadata.update_typescript_version("2.0.0a1", dry_run=True)

    assert lock_path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/cbtw-apac/HarborRAG.git",
        "git@github.com:cbtw-apac/HarborRAG.git",
        "ssh://git@github.com/cbtw-apac/HarborRAG.git",
    ],
)
def test_extract_repo_info_accepts_supported_github_remotes(remote: str) -> None:
    assert checks.extract_repo_info(remote) == "cbtw-apac/HarborRAG"


def test_extract_repo_info_rejects_non_github_hosts() -> None:
    assert (
        checks.extract_repo_info("https://example.com/cbtw-apac/HarborRAG.git", dry_run=True)
        == "unknown/repo"
    )


def test_version_update_preserves_surrounding_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pyproject = tmp_path / "sample.toml"
    pyproject.write_text(
        '[project]\nname = "sample"\nversion = "1.0.0"\n# keep this comment\n\n'
        "[tool.sample]\nenabled = true\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(
        versions.PACKAGES,
        "sample",
        {"path": ".", "pyproject": "sample.toml", "create_release": True},
    )
    monkeypatch.setattr(config, "repository_path", lambda relative: tmp_path / relative)

    versions.update_package_version("sample", "1.1.0")

    source = pyproject.read_text(encoding="utf-8")
    assert 'version = "1.1.0"' in source
    assert "# keep this comment" in source
    assert tomllib.loads(source)["tool"]["sample"]["enabled"] is True


def test_version_update_preserves_crlf_line_endings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pyproject = tmp_path / "sample.toml"
    with pyproject.open("w", encoding="utf-8", newline="") as stream:
        stream.write('[project]\r\nname = "sample"\r\nversion = "1.0.0"\r\n')
    monkeypatch.setitem(
        versions.PACKAGES,
        "sample",
        {"path": ".", "pyproject": "sample.toml", "create_release": True},
    )
    monkeypatch.setattr(config, "repository_path", lambda relative: tmp_path / relative)

    versions.update_package_version("sample", "1.1.0")

    assert pyproject.read_bytes() == (b'[project]\r\nname = "sample"\r\nversion = "1.1.0"\r\n')


def test_internal_dependency_update_preserves_extras_and_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pyproject = tmp_path / "sample.toml"
    pyproject.write_text(
        '[project]\nname = "sample"\nversion = "1.0.0"\n'
        "dependencies = [\"harborrag-core[crypto]>=1; python_version >= '3.12'\", "
        '"requests>=2"]\n',
        encoding="utf-8",
    )
    monkeypatch.setitem(
        versions.PACKAGES,
        "sample",
        {"path": ".", "pyproject": "sample.toml", "create_release": True},
    )
    monkeypatch.setattr(config, "repository_path", lambda relative: tmp_path / relative)

    changes = versions.update_internal_dependencies_for_package(
        "sample", {"harborrag-core"}, "2.1.0"
    )

    assert changes == [
        (
            "harborrag-core[crypto]>=1; python_version >= '3.12'",
            "harborrag-core[crypto]==2.1.0; python_version >= '3.12'",
        )
    ]
    dependencies = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
    assert dependencies == [
        "harborrag-core[crypto]==2.1.0; python_version >= '3.12'",
        "requests>=2",
    ]


def test_final_version_preserves_explicit_alpha_maturity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = (
        '[project]\nname = "sample"\nversion = "2.0.0"\nclassifiers = [\n'
        '  "Development Status :: 3 - Alpha",\n]\n'
    )
    (tmp_path / "sample.toml").write_text(project, encoding="utf-8")
    monkeypatch.setitem(
        versions.PACKAGES,
        "sample",
        {"path": ".", "pyproject": "sample.toml", "create_release": True},
    )
    monkeypatch.setattr(config, "repository_path", lambda relative: tmp_path / relative)

    versions.update_development_status_classifier("sample", "2.1.0")
    assert "Development Status :: 3 - Alpha" in (tmp_path / "sample.toml").read_text(
        encoding="utf-8"
    )

    versions.update_development_status_classifier("sample", "2.1.0b1")
    assert "Development Status :: 4 - Beta" in (tmp_path / "sample.toml").read_text(
        encoding="utf-8"
    )


def test_explicit_maturity_adds_a_missing_classifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pyproject = tmp_path / "sample.toml"
    pyproject.write_text(
        '[project]\nname = "sample"\nversion = "2.0.0"\n\n[build-system]\n'
        'requires = ["hatchling"]\n',
        encoding="utf-8",
    )
    monkeypatch.setitem(
        versions.PACKAGES,
        "sample",
        {"path": ".", "pyproject": "sample.toml", "create_release": True},
    )
    monkeypatch.setattr(config, "repository_path", lambda relative: tmp_path / relative)

    versions.update_development_status_classifier("sample", "2.1.0", development_status="beta")

    classifiers = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["classifiers"]
    assert classifiers == ["Development Status :: 4 - Beta"]


@pytest.mark.parametrize(
    "existing",
    [
        'classifiers = ["License :: OSI Approved :: Apache Software License"]\n',
        'classifiers = [\n    "License :: OSI Approved :: Apache Software License",\n]\n',
    ],
    ids=["inline", "multiline"],
)
def test_explicit_maturity_joins_an_existing_classifier_list(
    existing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pyproject = tmp_path / "sample.toml"
    pyproject.write_text(
        f'[project]\nname = "sample"\nversion = "2.0.0"\n{existing}\n[build-system]\n'
        'requires = ["hatchling"]\n',
        encoding="utf-8",
    )
    monkeypatch.setitem(
        versions.PACKAGES,
        "sample",
        {"path": ".", "pyproject": "sample.toml", "create_release": True},
    )
    monkeypatch.setattr(config, "repository_path", lambda relative: tmp_path / relative)

    versions.update_development_status_classifier("sample", "2.1.0", development_status="beta")

    classifiers = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["classifiers"]
    assert classifiers == [
        "Development Status :: 4 - Beta",
        "License :: OSI Approved :: Apache Software License",
    ]


def test_changelog_gate_checks_the_first_released_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n## [2.1.0] - 2026-08-14\n\nReady.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(checks, "REPOSITORY_ROOT", tmp_path)
    assert checks.check_changelog_updated("2.1.0")
    assert not checks.check_changelog_updated("2.2.0", dry_run=True)
    assert checks.extract_changelog_for_version("2.1.0") == "Ready."


def test_release_workflows_cover_every_release_package() -> None:
    publish_workflow = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    test_workflow = (ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8")
    for package_name in versions.get_packages_for_release():
        assert package_name in publish_workflow
        assert package_name in test_workflow
