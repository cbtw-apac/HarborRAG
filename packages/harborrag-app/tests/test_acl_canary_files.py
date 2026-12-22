"""Exercise canary writes and removals against real files after a successful preflight."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from harborrag_app.cli.acl_canary_files import CanaryFiles, check_canary_folder
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.security.canary_corpus import TENANT_A, CanaryDocument

pytestmark = [pytest.mark.unit, pytest.mark.acl]

_DOCUMENT = CanaryDocument("employees", "canary.md", "synthetic canary")


@pytest.fixture
def files(tmp_path: Path) -> CanaryFiles:
    """Prepare and check a source in a fresh mount."""
    root = tmp_path / "mount"
    root.mkdir()
    files = CanaryFiles(root, TENANT_A, _DOCUMENT.source_key)
    files.prepare()
    check_canary_folder(root)
    return files


@pytest.mark.parametrize("level", [0, 1, 2], ids=["source", "tenant", "canary-root"])
def test_directory_replaced_after_preflight_cannot_redirect_reset(
    files: CanaryFiles, tmp_path: Path, level: int
) -> None:
    """A swapped directory must never redirect a write, chmod or recursive deletion."""
    folder = files.root / files.relative
    swapped = (folder, folder.parent, folder.parent.parent)[level]
    outside = tmp_path / "outside"
    swapped.rename(outside)
    outside.chmod(0o700)
    swapped.symlink_to(outside, target_is_directory=True)
    target = outside / folder.relative_to(swapped)
    sentinel = target / "sentinel"
    sentinel.write_text("untouched", encoding="utf-8")

    with pytest.raises(HarborUnavailableError):
        files.prepare()
    with pytest.raises(HarborUnavailableError):
        files.reconcile([_DOCUMENT])
    with pytest.raises(HarborUnavailableError):
        files.remove()

    assert stat.S_IMODE(outside.stat().st_mode) == 0o700
    assert list(target.iterdir()) == [sentinel]
    assert sentinel.read_text(encoding="utf-8") == "untouched"
    assert swapped.is_symlink()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_unsafe_document_after_preflight_is_never_opened(
    files: CanaryFiles, tmp_path: Path, kind: str
) -> None:
    """A matching file outside the mount must retain its private mode and contents."""
    outside = tmp_path / "private"
    outside.write_text(_DOCUMENT.text, encoding="utf-8")
    outside.chmod(0o600)
    document = files.root / files.relative / _DOCUMENT.name
    if kind == "symlink":
        document.symlink_to(outside)
    elif kind == "hardlink":
        document.hardlink_to(outside)
    else:
        os.mkfifo(document)

    with pytest.raises(HarborUnavailableError) as refused:
        files.reconcile([_DOCUMENT])

    assert _DOCUMENT.name not in str(refused.value)
    assert outside.read_text(encoding="utf-8") == _DOCUMENT.text
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600


def test_removal_is_idempotent_and_scoped_to_one_source(files: CanaryFiles) -> None:
    """Retrying removal leaves a sibling source intact."""
    sibling = CanaryFiles(files.root, files.tenant, "other")
    sibling.prepare()
    assert files.reconcile([_DOCUMENT]) == 1
    files.remove()
    files.remove()
    assert not (files.root / files.relative).exists()
    assert (files.root / sibling.relative).is_dir()
