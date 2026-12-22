"""A source folder HarborRAG may not read fails as a permission problem, not as an outage."""

from __future__ import annotations

import errno
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from local_test_helpers import config, write_file

from harborrag_adapters.connectors import LocalFileConnector
from harborrag_adapters.connectors.exceptions import AuthorizationError
from harborrag_adapters.connectors.local.skips import path_digest
from harborrag_core.ingestion import FailureCategory, IngestionFailureClassifier

pytestmark = pytest.mark.unit

_ROOT_IGNORES_PERMISSIONS = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="root reads a folder whatever its mode",
)


@contextmanager
def _mode(path: Path, mode: int) -> Iterator[None]:
    """Give ``path`` a mode for the block, then make it removable again."""
    path.chmod(mode)
    try:
        yield
    finally:
        path.chmod(0o755)


def _assert_refused(source: Path) -> None:
    """Assert that building the connector fails once, for good, without naming the path."""
    with pytest.raises(AuthorizationError) as refused:
        LocalFileConnector(config(source))

    failure = IngestionFailureClassifier().classify("DiscoverSourceItems", refused.value)
    assert failure.category is FailureCategory.SOURCE_FORBIDDEN
    assert failure.retryable is False
    assert path_digest(source) in str(refused.value)
    assert source.name not in str(refused.value)
    assert refused.value.__suppress_context__


@_ROOT_IGNORES_PERMISSIONS
@pytest.mark.parametrize("mode", [0o000, 0o311, 0o444], ids=["closed", "unlistable", "unenterable"])
def test_a_folder_without_read_access_is_refused_before_the_walk(tmp_path: Path, mode: int) -> None:
    """Neither half of read access is enough: listing the folder and opening its entries.

    Mutants killed: the permission error of the first open let through, which a run retries
    for minutes; no look-up inside the folder, so mode ``0444`` fails only in the walk.
    """
    source = tmp_path / "acme-notes"
    write_file(source / "notes.md")

    with _mode(source, mode):
        _assert_refused(source)


@_ROOT_IGNORES_PERMISSIONS
@pytest.mark.parametrize("name", ["", "notes.md"], ids=["folder", "file"])
def test_a_source_below_a_closed_folder_is_refused(tmp_path: Path, name: str) -> None:
    """A source nobody may look up is unreadable, not missing.

    Mutant killed: the permission error of the existence check let through.
    """
    closed = tmp_path / "closed"
    write_file(closed / "acme-notes" / "notes.md")

    with _mode(closed, 0o000):
        _assert_refused(closed / "acme-notes" / name)


@pytest.mark.parametrize("step", ["look-up", "open"])
def test_a_denied_source_is_refused_whoever_runs_the_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The same refusal with the denial raised by hand, so it is also checked as root.

    Mutant killed: only one of the two places that touch the source translated.
    """
    source = tmp_path / "acme-notes"
    write_file(source / "notes.md")
    real_exists, real_open = Path.exists, os.open

    def denied() -> PermissionError:
        return PermissionError(errno.EACCES, "Permission denied", str(source))

    def exists(path: Path, *, follow_symlinks: bool = True) -> bool:
        if path == source:
            raise denied()
        return real_exists(path, follow_symlinks=follow_symlinks)

    def open_(path: str | Path, flags: int, *args: int, **kwargs: int | None) -> int:
        if Path(path) == source:
            raise denied()
        return real_open(path, flags, *args, **kwargs)

    if step == "look-up":
        monkeypatch.setattr(Path, "exists", exists)
    else:
        monkeypatch.setattr(os, "open", open_)

    _assert_refused(source)


def test_a_missing_folder_stays_a_configuration_error(tmp_path: Path) -> None:
    """A wrong path is the connection's mistake, not a permission.

    Mutant killed: every failed look-up reported as a permission problem.
    """
    with pytest.raises(ValueError, match="does not exist"):
        config(tmp_path / "missing")


@_ROOT_IGNORES_PERMISSIONS
def test_an_unreadable_subfolder_is_still_skipped(tmp_path: Path) -> None:
    """One closed subfolder does not stop the rest of the source.

    Mutant killed: the permission check applied to every folder of the walk.
    """
    write_file(tmp_path / "notes.md")
    closed = write_file(tmp_path / "closed" / "plan.md").parent
    connector = LocalFileConnector(config(tmp_path))

    with _mode(closed, 0o000):
        found = [Path(record.locator).name for record in connector.discover()]

    assert found == ["notes.md"]
    assert [skip.reason for skip in connector.skipped] == ["unreadable"]
