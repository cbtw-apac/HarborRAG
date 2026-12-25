"""Check the path and mount rules for local file connections."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from harborrag_core.ingestion.policies import IngestionFailureClassifier
from harborrag_runtime.config.connectors.models import ConnectionValidationError, validate
from harborrag_runtime.config.connectors.models.local_file import (
    LOCAL_SOURCE_ROOT_VARIABLE,
    local_source_root,
)
from harborrag_runtime.config.errors import ConnectorConfigurationError
from harborrag_runtime.ingestion.connections import build_connector_from_parts

_CONTAINER_ROOT = str(Path("/data/sources").resolve())
_OUTSIDE = str(Path("/proc/self").resolve())
pytestmark = pytest.mark.unit


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Set a source root with one empty subfolder."""
    allowed = tmp_path / "sources"
    (allowed / "handbook").mkdir(parents=True)
    monkeypatch.setenv(LOCAL_SOURCE_ROOT_VARIABLE, str(allowed))
    return allowed


def _issue(source_path: str) -> str:
    with pytest.raises(ConnectionValidationError) as caught:
        validate("local_file", {}, {"source_path": source_path})
    assert caught.value.issues[0].field == "config.source_path"
    return caught.value.issues[0].issue


def test_paths_inside_the_root_are_accepted(root: Path) -> None:
    """Accept both the root and paths below it."""
    validate("local_file", {}, {"source_path": str(root)})
    validate("local_file", {}, {"source_path": str(root / "handbook")})


def test_paths_outside_or_relative_are_refused(root: Path, tmp_path: Path) -> None:
    """Require absolute paths contained in the configured root."""
    (tmp_path / "secrets").mkdir()

    assert _issue(_OUTSIDE).startswith("must be inside")
    assert _issue(str(root / ".." / "secrets")).startswith("must be inside")
    assert _issue("handbook") == "must be an absolute path"


def test_paths_escaping_through_a_link_are_refused(root: Path, tmp_path: Path) -> None:
    """Check containment after resolving symbolic links."""
    outside = tmp_path / "secrets"
    outside.mkdir()
    try:
        (root / "escape").symlink_to(outside, target_is_directory=True)
    except OSError as error:  # Windows without the symlink privilege
        pytest.skip(f"cannot create a symlink here: {error}")

    assert _issue(str(root / "escape")).startswith("must be inside")


def test_the_root_comes_only_from_the_root_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the connector path separate from the installation's trust boundary."""
    monkeypatch.delenv(LOCAL_SOURCE_ROOT_VARIABLE, raising=False)
    assert local_source_root({"LOCAL_SOURCE_PATH": "./docs"}) is None
    assert local_source_root({LOCAL_SOURCE_ROOT_VARIABLE: _CONTAINER_ROOT}) == Path(_CONTAINER_ROOT)

    monkeypatch.setenv("LOCAL_SOURCE_PATH", str(tmp_path))
    assert local_source_root() is None
    validate("local_file", {}, {"source_path": "/anywhere"})


def test_a_stored_container_path_passes_with_the_container_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allow a stored container path to be validated on the host."""
    monkeypatch.setenv(LOCAL_SOURCE_ROOT_VARIABLE, _CONTAINER_ROOT)
    monkeypatch.setenv("LOCAL_SOURCE_PATH", "./docs")
    validate("local_file", {}, {"source_path": _CONTAINER_ROOT})


def _check_connector(path: str) -> None:
    """Build and close a local connector as an API connection test would."""
    connector = build_connector_from_parts(
        "local_file",
        tenant_id="acme",
        credentials={},
        config={"source_path": path},
        tuning={},
        secret_values={},
    )
    connector.close()


def test_workers_refuse_to_build_a_connection_outside_the_root(root: Path) -> None:
    """Repeat the containment check when building a stored connection."""
    with pytest.raises(ConnectorConfigurationError, match="must be inside"):
        _check_connector(_OUTSIDE)


def test_mount_guard_rejects_only_an_empty_or_unavailable_root(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Protect the mounted root while retaining normal empty subfolder behavior."""
    monkeypatch.setenv("HARBORRAG_REQUIRE_NONEMPTY_LOCAL_ROOT", "true")
    _check_connector(str(root / "handbook"))
    (root / "handbook").rmdir()

    # A temporary mount problem must not invalidate the stored connection on import.
    validate("local_file", {}, {"source_path": str(root)})
    with pytest.raises(ConnectorConfigurationError, match="local source root is empty"):
        _check_connector(str(root))

    root.rmdir()
    with pytest.raises(ConnectorConfigurationError, match="local source root is unavailable"):
        _check_connector(str(root))
    root.mkdir()
    (root / "note.md").write_text("restored", encoding="utf-8")
    _check_connector(str(root))


def test_mount_guard_leaves_a_brief_io_error_retryable(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A share that drops for a moment must not become a permanent configuration error."""
    monkeypatch.setenv("HARBORRAG_REQUIRE_NONEMPTY_LOCAL_ROOT", "true")

    def fail_read(_path: object) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(os, "scandir", fail_read)
    with pytest.raises(OSError) as caught:
        _check_connector(str(root))

    assert caught.value.errno == errno.EIO
    assert IngestionFailureClassifier().classify("DISCOVER", caught.value).retryable


def test_empty_directory_is_valid_without_the_mount_guard(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leave installations that do not request mount protection unchanged."""
    monkeypatch.delenv("HARBORRAG_REQUIRE_NONEMPTY_LOCAL_ROOT", raising=False)
    (root / "handbook").rmdir()
    _check_connector(str(root))
