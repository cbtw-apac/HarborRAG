import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILES = {
    "api": ROOT / "deploy/docker/Dockerfile.api",
    "cli": ROOT / "deploy/docker/Dockerfile.cli",
    "mcp": ROOT / "deploy/docker/Dockerfile.mcp",
    "worker": ROOT / "deploy/docker/Dockerfile.temporal-worker",
}

BASE_IMAGE = "FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim"
"""The uv base image ships uv preinstalled, so nothing pip-installs it. It must be a glibc build:
the locked temporalio, PyTorch, TorchVision and ONNX Runtime releases publish manylinux wheels
only, so the musl (alpine) variants cannot be used.
"""
INSTALL_MARKER = "RUN uv export"
"""Everything after this marker is the dependency-installation block."""


@pytest.mark.parametrize("image", DOCKERFILES)
def test_release_image_installs_from_the_frozen_lock(image: str) -> None:
    dockerfile = DOCKERFILES[image].read_text(encoding="utf-8")

    assert "COPY pyproject.toml uv.lock" in dockerfile
    assert "uv export --quiet --frozen --package " in dockerfile
    assert "--no-default-groups --no-dev --no-hashes --no-emit-workspace" in dockerfile
    assert "--constraint /tmp/harborrag-lock.txt" in dockerfile
    assert "pip install --upgrade" not in dockerfile


@pytest.mark.parametrize(
    "dockerfile", sorted((ROOT / "deploy/docker").glob("Dockerfile.*")), ids=lambda path: path.name
)
def test_release_image_builds_from_the_two_distributions(dockerfile: Path) -> None:
    """The layers have no pyproject.toml of their own; the root builds them as ``harborrag``."""
    text = dockerfile.read_text(encoding="utf-8")

    for match in re.finditer(r"packages/[\w.-]+/pyproject\.toml", text):
        assert match.group() == "packages/harborrag-mcp-server/pyproject.toml", match.group()
    assert "-e packages/harborrag-" not in text
    installs_mcp_server = "-e 'packages/harborrag-mcp-server" in text
    assert installs_mcp_server == dockerfile.name.startswith("Dockerfile.mcp")


@pytest.mark.parametrize("image", DOCKERFILES)
def test_release_image_uses_the_shared_glibc_uv_base(image: str) -> None:
    """All four images must share one base so the toolchain cannot drift apart."""
    dockerfile = DOCKERFILES[image].read_text(encoding="utf-8")

    assert dockerfile.splitlines()[0] == BASE_IMAGE


@pytest.mark.parametrize("image", DOCKERFILES)
def test_release_image_installs_into_the_system_environment(image: str) -> None:
    """``uv pip install`` refuses to run outside a virtualenv without ``--system``."""
    dockerfile = DOCKERFILES[image].read_text(encoding="utf-8")

    for line in dockerfile.splitlines():
        if "uv pip install" in line:
            assert "--system" in line, line


def test_worker_image_contains_only_worker_packages() -> None:
    dockerfile = DOCKERFILES["worker"].read_text(encoding="utf-8")
    install_block = dockerfile.split(INSTALL_MARKER, 1)[1]

    assert "-e '.[production]'" in install_block
    assert "--extra api" not in install_block
    assert "packages/harborrag-mcp-server" not in install_block


def test_api_image_contains_control_plane_and_retrieval_dependencies() -> None:
    dockerfile = DOCKERFILES["api"].read_text(encoding="utf-8")
    install_block = dockerfile.split(INSTALL_MARKER, 1)[1]

    extras = "api,chunking-code,control-plane,falkordb,llm,postgres,qdrant,s3,temporal"
    assert "--package harborrag " in install_block
    for extra in extras.split(","):
        assert f"--extra {extra} " in install_block
    assert f"-e '.[{extras}]'" in install_block
    # ``production`` is the worker's parser and observability stack; the API needs none of it.
    assert "production" not in install_block
    assert "pdf-docling" not in install_block
    assert "torch==" not in install_block


def test_api_image_bundles_configuration_and_runs_unprivileged() -> None:
    dockerfile = DOCKERFILES["api"].read_text(encoding="utf-8")

    assert "COPY config ./config" in dockerfile
    assert "USER harborrag" in dockerfile
    assert "HEALTHCHECK " in dockerfile
    assert "/healthz" in dockerfile
    assert "/readyz" not in dockerfile
    assert "build-essential" not in dockerfile
    assert 'CMD ["python", "-m", "harborrag_app.api.serve"]' in dockerfile


@pytest.mark.parametrize("image", DOCKERFILES)
def test_release_images_run_as_the_unprivileged_application_user(image: str) -> None:
    dockerfile = DOCKERFILES[image].read_text(encoding="utf-8")

    assert "USER harborrag" in dockerfile
    assert "--uid 10001" in dockerfile


def test_mcp_image_installs_its_declared_runtime_stack() -> None:
    """``[reader]`` brings in the storage drivers the runtime layer serves from.

    harborrag_memory ships in the harborrag wheel with the other layers; the server still never
    imports it (contract 13).
    """
    dockerfile = DOCKERFILES["mcp"].read_text(encoding="utf-8")
    install_block = dockerfile.split(INSTALL_MARKER, 1)[1]

    assert "--package harborrag-mcp-server " in install_block
    assert "-e 'packages/harborrag-mcp-server[reader]'" in install_block
    assert "-e '.[reader]'" in install_block
    assert "--extra api" not in install_block
    assert "COPY config ./config" in dockerfile
    assert 'ENTRYPOINT ["python", "-m", "harborrag_mcp_server"]' in dockerfile


def test_worker_image_excludes_torch() -> None:
    """Docling was torch's only consumer in the resolved dependency graph.

    It left the worker with the switch to LiteParse. No first-party code imports torch, and RapidOCR
    runs on onnxruntime, so the CPU image must not carry the ~2GB wheel back in.
    """
    dockerfile = DOCKERFILES["worker"].read_text(encoding="utf-8")

    assert "torch" not in dockerfile
    assert "download.pytorch.org" not in dockerfile
    assert "/root/.cache" not in dockerfile
