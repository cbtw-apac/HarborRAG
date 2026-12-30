"""Verify the exact wheel and source archive selected for PyPI."""

import os
import tarfile
import tomllib
import zipfile
from email import message_from_bytes
from pathlib import Path

from packaging.version import Version


def verify(package: str, tag: str, prerelease: bool, root: Path) -> None:
    """Reject mismatched tags, release channels and built distribution metadata."""
    manifest = root / "packages" / package / "pyproject.toml"
    project = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]
    version = project["version"]
    if project["name"] != package or tag != f"{package}-v{version}":
        raise ValueError("The release tag must match the package name and version")
    if Version(version).is_prerelease != prerelease:
        raise ValueError("The GitHub prerelease flag must agree with the package version")

    dist = root / "release-dist"
    (wheel,) = dist.glob("*.whl")
    (source,) = dist.glob("*.tar.gz")
    with zipfile.ZipFile(wheel) as archive:
        (metadata,) = (name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        wheel_info = message_from_bytes(archive.read(metadata))
    with tarfile.open(source, "r:gz") as tar:
        (entry,) = (
            name for name in tar.getnames() if name.count("/") == 1 and name.endswith("/PKG-INFO")
        )
        stream = tar.extractfile(entry)
        if stream is None:
            raise ValueError("Missing source metadata")
        source_info = message_from_bytes(stream.read())
    for info in (wheel_info, source_info):
        if info["Name"] != package or info["Version"] != version:
            raise ValueError("Built metadata does not match the release")


if __name__ == "__main__":
    verify(
        os.environ["PACKAGE"],
        os.environ["TAG_NAME"],
        os.environ["PRERELEASE"] == "true",
        Path.cwd(),
    )
