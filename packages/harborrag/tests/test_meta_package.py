from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

import harborrag
from harborrag import (
    AccessContext,
    ChatPrompt,
    Document,
    ExecutionMode,
    GraphPathQuery,
    GraphPathRequest,
    GraphSubgraphQuery,
    GraphSubgraphRequest,
    GraphTripletQuery,
    GraphTripletRequest,
    HarborChatMessage,
    HarborChatRequest,
    HarborRAG,
    HarborRAGConfig,
    RelationType,
    RetrievalLane,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]


def test_meta_exports_implemented_public_facade() -> None:
    assert Document.__name__ == "Document"
    assert AccessContext.__name__ == "AccessContext"
    assert HarborRAG.__name__ == "HarborRAG"
    assert HarborRAGConfig.__name__ == "HarborRAGConfig"
    assert ExecutionMode.DIRECT == "direct"
    assert RetrievalLane.HYBRID == "hybrid"
    assert ChatPrompt.CONCISE == "concise"
    assert RelationType.LINKS_TO == "links_to"
    assert "CompositionRoot" not in harborrag.__all__


def test_every_declared_public_export_resolves() -> None:
    assert set(harborrag.__all__) <= set(dir(harborrag))
    assert all(getattr(harborrag, name) is not None for name in harborrag.__all__)


def test_chat_sdk_request_is_constructible_from_public_exports() -> None:
    request = HarborChatRequest(messages=(HarborChatMessage.user("Hello"),))

    assert request.messages[0].content == "Hello"


def test_graph_sdk_requests_are_constructible_from_public_exports() -> None:
    access = AccessContext(principal_id="user-1", tenant_id="tenant-1")

    triplet = GraphTripletRequest(
        access=access,
        query=GraphTripletQuery(subject="document-1"),
    )
    path = GraphPathRequest(
        access=access,
        query=GraphPathQuery(start_node="document-1", end_node="document-2"),
    )
    subgraph = GraphSubgraphRequest(
        access=access,
        query=GraphSubgraphQuery(start_node="document-1"),
    )

    assert triplet.access == path.access == subgraph.access == access


def test_base_install_declares_no_provider_sdk() -> None:
    """The base install stays provider-free.

    The root ``pyproject.toml`` builds the ``harborrag`` distribution, which carries every layer
    and the ``harborrag`` console script, so its base dependencies are the layers' own: Typer,
    Rich, Pydantic, SQLAlchemy and the like. Provider SDKs, storage drivers and transports stay in
    extras, which is the property this test and
    ``test_base_facade_import_does_not_load_optional_providers`` exist to protect.
    """
    project = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    base = {Requirement(requirement).name.lower() for requirement in project["dependencies"]}
    extras = project["optional-dependencies"]

    assert project["name"] == "harborrag"
    assert not base & {
        "aiobotocore",
        "asyncpg",
        "falkordb",
        "fastapi",
        "fastmcp",
        "litellm",
        "qdrant-client",
        "temporalio",
    }
    assert extras["chat"] == extras["llm"]
    assert set(extras["parsers-all"]) <= set(extras["all"])


def test_base_facade_import_does_not_load_optional_providers() -> None:
    script = """
import sys
import harborrag
from harborrag import HarborRAG

assert HarborRAG.__name__ == "HarborRAG"
for module in ("aiobotocore", "falkordb", "litellm", "qdrant_client", "temporalio"):
    assert module not in sys.modules, module
"""

    subprocess.run([sys.executable, "-c", script], check=True, timeout=15)
