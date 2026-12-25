"""Exercise the production source mounts with locally built API and worker images."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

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
@pytest.mark.parametrize("runtime", ["checkout", "image"])
@pytest.mark.parametrize(
    ("service", "image", "compose_file"),
    [
        ("api", "harborrag-api-api", "docker-compose.yml"),
        (
            "temporal-worker",
            "harborrag-temporal-temporal-worker",
            "docker-compose.temporal.yml",
        ),
    ],
)
def test_local_source_mount_lifecycle(
    tmp_path: Path, service: str, image: str, compose_file: str, runtime: str
) -> None:
    """Discover a read-only file, reject a vanished bind source and fail without a mount.

    The image runs once with the checkout's runtime and once with its own, which may
    predate the empty-root check: moving the target must protect that one as well.
    """
    # Keep the real mount and policy, but isolate the probe from the stack's networks,
    # secrets and volumes.
    shipped = yaml.safe_load((COMPOSE / compose_file).read_text(encoding="utf-8"))
    definition = shipped["services"][service]
    (mount,) = [volume for volume in definition["volumes"] if isinstance(volume, dict)]
    volumes = [mount]
    if runtime == "checkout":
        source_code = "packages/harborrag-runtime/src"
        volumes.append(
            {
                "type": "bind",
                "source": str(ROOT / source_code),
                "target": f"/app/{source_code}",
                "read_only": True,
                "bind": {"create_host_path": False},
            }
        )
    names = (
        "LOCAL_SOURCE_PATH",
        "HARBORRAG_LOCAL_SOURCE_ROOT",
        "HARBORRAG_REQUIRE_NONEMPTY_LOCAL_ROOT",
    )
    probe = {
        "image": image,
        "network_mode": "none",
        "environment": {name: definition["environment"][name] for name in names},
        "volumes": volumes,
    }
    base = tmp_path / "compose.yml"
    base.write_text(yaml.safe_dump({"services": {service: probe}}), encoding="utf-8")
    project = f"source-test-{uuid4().hex}"
    source = tmp_path / "local notes"
    source.mkdir()
    note = source / "note.md"
    note.write_text("Integration test", encoding="utf-8")

    def discover(target: str = "/data/sources") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                project,
                "-f",
                str(base),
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
            env={
                **os.environ,
                "HARBORRAG_LOCAL_SOURCE_DIR": str(source),
                "HARBORRAG_LOCAL_SOURCE_TARGET": target,
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    mounted = discover()
    assert mounted.returncode == 0, mounted.stderr
    assert mounted.stdout.splitlines() == ["1", "True"]

    # dev.sh moves the target when the configured folder is missing.
    unmounted = discover("/data/local-source-missing")
    assert unmounted.returncode != 0
    assert "ConnectorConfigurationError" in unmounted.stderr
    if runtime == "image":
        return

    # A folder can disappear after dev.sh checks it but before Docker binds it.
    source.rename(tmp_path / "moved")
    vanished = discover()
    assert vanished.returncode != 0
    if source.exists():
        # Docker Desktop can recreate a bind source even with create_host_path disabled.
        assert "local source root is empty" in vanished.stderr
    else:
        assert str(source) in vanished.stderr
