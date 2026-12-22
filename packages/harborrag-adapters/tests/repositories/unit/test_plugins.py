from __future__ import annotations

from typing import Any

import pytest

from harborrag_adapters.repositories.plugin import RepositoryDependencies
from harborrag_adapters.repositories.vector.qdrant import client as qdrant_client_module
from harborrag_adapters.repositories.vector.qdrant import query as qdrant_query_module
from harborrag_adapters.repositories.vector.qdrant import repository as qdrant_repository_module
from harborrag_adapters.repositories.vector.qdrant.config import QdrantVectorConfig
from harborrag_adapters.repositories.vector.qdrant.plugin import QdrantVectorPlugin
from harborrag_adapters.repositories.vector.qdrant.repository import (
    QdrantVectorRepository,
)


class _Sentinel:
    """Stands in for an optional provider SDK module without touching the network."""

    def __init__(self, **attrs: Any) -> None:
        self.__dict__.update(attrs)


def test_qdrant_vector_plugin_builds_unconnected_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(qdrant_client_module, "AsyncQdrantClient", _Sentinel)
    monkeypatch.setattr(qdrant_repository_module, "qm", _Sentinel())
    monkeypatch.setattr(qdrant_query_module, "qm", _Sentinel())
    plugin = QdrantVectorPlugin()
    repository = plugin.create(
        QdrantVectorConfig(url="https://qdrant.invalid"),
        RepositoryDependencies(),
    )
    assert isinstance(repository, QdrantVectorRepository)
