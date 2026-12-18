"""Exercise the production source overrides with locally built API and worker images."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy/compose"
DISCOVER = """
import os
from contextlib import closing
from harborrag_runtime.ingestion.connections import build_connector_from_parts

path = os.environ["LOCAL_SOURCE_PATH"]
local = build_connector_from_parts(
    "local_file", tenant_id="test", credentials={}, config={"source_path": path},
    tuning={}, secret_values={},
)
with closing(local) as connector:
    print(len(list(connector.discover())))
    print(bool(os.statvfs(path).f_flag & os.ST_RDONLY))
"""


@pytest.mark.integration
@pytest.mark.parametrize(
    ("service", "image", "override"),
    [
        ("api", "harborrag-api-api", "docker-compose.local-source.yml"),
        (
            "temporal-worker",
            "harborrag-temporal-temporal-worker",
            "docker-compose.temporal.local-source.yml",
        ),
    ],
)
def test_local_source_mount_lifecycle(
    tmp_path: Path, service: str, image: str, override: str
) -> None:
    """Discover a read-only file, reject a vanished bind source and fail without a mount."""
    # Keep the real override, but isolate the probe from stack networks, secrets and volumes.
    base = tmp_path / "compose.yml"
    # Use the checkout's runtime policy even when the cached image predates the change.
    runtime = "packages/harborrag-runtime/src"
    base.write_text(
        f"""services:
  {service}:
    image: {image}
    network_mode: none
    environment:
      LOCAL_SOURCE_PATH: /data/sources
      HARBORRAG_LOCAL_SOURCE_ROOT: /data/sources
    volumes:
      - type: bind
        source: {ROOT / runtime}
        target: /app/{runtime}
        read_only: true
        bind:
          create_host_path: false
""",
        encoding="utf-8",
    )
    project = f"source-test-{uuid4().hex}"
    source = tmp_path / "local notes"
    source.mkdir()
    note = source / "note.md"
    note.write_text("Integration test", encoding="utf-8")

    def discover(*, mount: bool) -> subprocess.CompletedProcess[str]:
        files = ["-f", str(base)]
        if mount:
            files.extend(["-f", str(COMPOSE / override)])
        return subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                project,
                *files,
                "run",
                "--rm",
                "--no-deps",
                "--pull",
                "never",
                "-T",
                service,
                "python",
                "-c",
                DISCOVER,
            ],
            cwd=tmp_path,
            env={**os.environ, "HARBORRAG_LOCAL_SOURCE_DIR": str(source)},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    mounted = discover(mount=True)
    assert mounted.returncode == 0, mounted.stderr
    assert mounted.stdout.splitlines() == ["1", "True"]

    # A folder can disappear after dev.sh checks it but before Docker binds it.
    source.rename(tmp_path / "moved")
    vanished = discover(mount=True)
    assert vanished.returncode != 0
    if source.exists():
        # Docker Desktop can recreate a bind source even with create_host_path disabled.
        assert "local source root is empty" in vanished.stderr
    else:
        assert str(source) in vanished.stderr

    unmounted = discover(mount=False)
    assert unmounted.returncode != 0
    assert "Local source path does not exist: /data/sources" in unmounted.stderr
