"""Ensure the upload matches the release even when the workflow is triggered manually via GitHub."""

import io
import tarfile
import zipfile
from pathlib import Path

import pytest
from scripts.check_release_dist import verify

pytestmark = [pytest.mark.unit, pytest.mark.workflow]


def _build(root: Path, wheel_version: str, source_version: str) -> None:
    package = root / "packages/harborrag"
    package.mkdir(parents=True)
    (package / "pyproject.toml").write_text('[project]\nname="harborrag"\nversion="2.0.0"\n')
    dist = root / "release-dist"
    dist.mkdir()
    with zipfile.ZipFile(dist / "example.whl", "w") as wheel:
        wheel.writestr("example.dist-info/METADATA", f"Name: harborrag\nVersion: {wheel_version}\n")
    with tarfile.open(dist / "example.tar.gz", "w:gz") as archive:
        data = f"Name: harborrag\nVersion: {source_version}\n".encode()
        info = tarfile.TarInfo("example/PKG-INFO")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))


def test_both_archives_must_match_the_tag_and_channel(tmp_path: Path) -> None:
    _build(tmp_path, "2.0.0", "2.0.0")
    verify("harborrag", "harborrag-v2.0.0", False, tmp_path)
    with pytest.raises(ValueError, match="tag"):
        verify("harborrag", "harborrag-v2.1.0", False, tmp_path)
    with pytest.raises(ValueError, match="prerelease"):
        verify("harborrag", "harborrag-v2.0.0", True, tmp_path)


@pytest.mark.parametrize(("wheel", "source"), [("2.0.0", "2.1.0"), ("2.1.0", "2.0.0")])
def test_reject_mismatched_built_version(tmp_path: Path, wheel: str, source: str) -> None:
    _build(tmp_path, wheel, source)
    with pytest.raises(ValueError, match="metadata"):
        verify("harborrag", "harborrag-v2.0.0", False, tmp_path)
