"""Check which folder dev.sh mounts for the local connector."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from .dev_script_support import bootstrap_project


@pytest.mark.unit
@pytest.mark.parametrize(
    ("setting", "expected_folder", "warning"),
    [
        pytest.param(None, "docs", "", id="fresh-bootstrap"),
        ("", "", "LOCAL_SOURCE_PATH is not set"),
        ("LOCAL_SOURCE_PATH=", "", "LOCAL_SOURCE_PATH is not set"),
        ("LOCAL_SOURCE_PATH=./missing", "", "source directory does not exist"),
        pytest.param(None, "", "source directory does not exist", id="docs-deleted"),
        ("LOCAL_SOURCE_PATH=./notes # local files", "notes", ""),
        ("LOCAL_SOURCE_PATH=./docs\n LOCAL_SOURCE_PATH = ./notes  ", "notes", ""),
        ("LOCAL_SOURCE_PATH=$(touch executed)", "", "source directory does not exist"),
        ('LOCAL_SOURCE_PATH="./my notes"  # comment\r\n', "my notes", ""),
        ("LOCAL_SOURCE_PATH='./notes #1' # comment", "notes #1", ""),
        (r"LOCAL_SOURCE_PATH=C:\Users\me\notes", "notes", ""),
        (r"LOCAL_SOURCE_PATH=Z:\unavailable", "", "Cannot convert LOCAL_SOURCE_PATH"),
    ],
)
def test_dev_up_resolves_the_same_mount_for_api_and_worker(
    tmp_path: Path, setting: str | None, expected_folder: str, warning: str
) -> None:
    """Start from the shipped templates and check both Compose calls, including GPU mode."""
    bootstrap = bootstrap_project(tmp_path, database_volume=False)()
    assert bootstrap.returncode == 0, bootstrap.stderr
    if setting is not None:
        (tmp_path / "env/.env.connector").write_text(setting, encoding="utf-8")
        # A real docs folder must never hide an invalid or omitted setting.
        (tmp_path / "docs").mkdir()
    if expected_folder:
        (tmp_path / expected_folder).mkdir(exist_ok=True)

    fake_bin = tmp_path / "fake-bin"
    wslpath = fake_bin / "wslpath"
    wslpath.write_text(
        r"""#!/usr/bin/env sh
[ "$1" = "-u" ] && [ "$2" = 'C:\Users\me\notes' ] || exit 7
printf '%s\n' "$PWD/notes"
""",
        encoding="utf-8",
    )
    wslpath.chmod(0o755)
    docker = fake_bin / "docker"
    docker.write_text(
        r"""#!/usr/bin/env sh
case " $* " in
  *" config --services "*) printf 'api\n' ;;
  *" up "*)
    printf '%s source_dir=%s name=%s\n' "$*" \
      "$HARBORRAG_LOCAL_SOURCE_DIR" "$HARBORRAG_LOCAL_SOURCE_NAME" >> docker.log
    ;;
esac
""",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["bash", "scripts/deployment/dev.sh", "up", "--device", "gpu"],
        cwd=tmp_path,
        env={
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "HARBORRAG_LOCAL_SOURCE_DIR": str(tmp_path / "stale"),
            "HARBORRAG_LOCAL_SOURCE_NAME": "stale",
        },
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "executed").exists()
    calls = (tmp_path / "docker.log").read_text(encoding="utf-8").splitlines()
    (api,) = [line for line in calls if "--project-name harborrag-api" in line]
    (worker,) = [line for line in calls if "--profile worker up" in line]
    assert "docker-compose.temporal.gpu.yml" in worker
    # Without a folder, mount one every checkout has, and keep it out of /data/sources.
    expected_dir = tmp_path / (expected_folder or "config")
    expected_name = "sources" if expected_folder else "local-source-missing"
    for call in (api, worker):
        assert call.endswith(f"source_dir={expected_dir} name={expected_name}")
    if warning:
        assert warning in result.stderr
        assert "Nothing is mounted" in result.stderr
    else:
        assert "Nothing is mounted" not in result.stderr


@pytest.mark.unit
def test_sharepoint_login_needs_no_local_source_folder(tmp_path: Path) -> None:
    """The one-off login container mounts a folder every checkout has, not docs/."""
    bootstrap = bootstrap_project(tmp_path, database_volume=False)()
    assert bootstrap.returncode == 0, bootstrap.stderr
    fake_bin = tmp_path / "fake-bin"
    docker = fake_bin / "docker"
    docker.write_text(
        r"""#!/usr/bin/env sh
case " $* " in
  *" run "*) printf '%s %s' "$HARBORRAG_LOCAL_SOURCE_DIR" "$HARBORRAG_LOCAL_SOURCE_NAME" > mount ;;
esac
""",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["bash", "scripts/deployment/dev.sh", "sharepoint-login", "--tenant", "acme"],
        cwd=tmp_path,
        env={"PATH": f"{fake_bin}:{os.environ['PATH']}"},
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    mount = (tmp_path / "mount").read_text(encoding="utf-8")
    assert mount == f"{tmp_path / 'config'} local-source-missing"
