"""``vector_search`` takes its default ``top_k`` from the live ``retrieval.top_k`` override."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from acl_support import CanaryAccess, canary_access
from pydantic import SecretStr

import harborrag_mcp_server
from harborrag_adapters.repositories.database.control_plane.reader_grants import (
    MCP_READER_LOGIN,
    ReaderLoginReach,
)
from harborrag_core.config_store import SettingsLevel, SettingsSnapshot
from harborrag_core.config_store.resolution import EffectiveSettings, EffectiveValue
from harborrag_core.contracts.reader import RetrievalLane, RetrievalRequest, RetrievalResponse
from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_engine.retrieval.service.contracts import (
    RetrievalDiagnostics,
    RuntimeRetrievalReport,
)
from harborrag_engine.security import AccessService
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import McpConfigurationStore
from harborrag_mcp_server.server.server import McpServer
from harborrag_runtime.composition.readers import open_reader_application
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config_store import CachedConfigProvider
from harborrag_runtime.config_store.defaults import registry_for

pytestmark = pytest.mark.unit

PACKAGED_CONFIG = Path(harborrag_mcp_server.__file__).parent / "defaults" / "mcp.yaml"


class FakeConfigProvider:
    """Reports one tenant-level ``retrieval.top_k`` override, or the default origin."""

    def __init__(self, override: int | None) -> None:
        self.override = override
        self.levels: list[str] = []

    async def effective(self, tenant_id: str, level: SettingsLevel) -> EffectiveSettings:
        """Return the configured override, recording which level was asked for."""
        del tenant_id
        self.levels.append(str(level))
        if self.override is None:
            value = EffectiveValue(5, "default")
        else:
            value = EffectiveValue(self.override, "tenant")
        return EffectiveSettings(1, {"retrieval.top_k": value})


class RecordingRetrieval:
    """Retrieval facade that records each request and returns ``hits`` results."""

    def __init__(self, hits: int) -> None:
        self.hits = hits
        self.requests: list[RetrievalRequest] = []

    async def search(self, request: RetrievalRequest) -> RetrievalResponse:
        """Record the request and return the canned results."""
        self.requests.append(request)
        results = tuple(
            RetrievalResult(
                id=f"chunk-{index}",
                text=f"text {index}",
                score=1.0 - index / 100,
                metadata={
                    "document_id": "document-1",
                    "document_version_id": "version-1",
                    "record_kind": "evidence",
                    "chunk_kind": ["text"],
                    "connector_type": "local",
                    "citation_locator": {},
                    "retrieval_source": "qdrant-authoritative",
                    "document_title": "Document One",
                    "section_path": ["Section 1"],
                },
            )
            for index in range(self.hits)
        )
        return RetrievalResponse(
            request_id="retrieval-1",
            lane=request.lane,
            results=results[: request.top_k],
            diagnostics={
                "candidate_hits": self.hits,
                "stale_candidates": 0,
                "unpublished_candidates": 0,
                "malformed_candidates": 0,
                "search_window": self.hits,
                "graph_nodes": 0,
                "graph_relations": 0,
                "graph_truncated": False,
                "duration_ms": 0.0,
                "graph_documents": [],
            },
        )


@pytest.fixture
def canary() -> CanaryAccess:
    """Return the canary permission store whose ``hr.user`` key makes every call."""
    return canary_access()


def _server(
    provider: FakeConfigProvider, retrieval: RecordingRetrieval, canary: CanaryAccess
) -> McpServer:
    """Serve the packaged configuration over ``retrieval``, with ``provider``'s settings."""
    runtime = SimpleNamespace(retrieval=retrieval)
    server = McpServer(
        runtime=runtime,
        audit=McpAuditLog(),
        config_provider=provider,  # type: ignore[arg-type]  # the registry reads only effective()
        access=canary.service,
    )
    server.configuration = McpConfigurationStore.load(
        path=PACKAGED_CONFIG, specs=server.catalog_specs(), audit=server.audit
    )
    return server


async def _search(
    server: McpServer, canary: CanaryAccess, **arguments: object
) -> dict[str, object]:
    """Call ``vector_search`` as hr.user with ``arguments`` beside the query."""
    caller = await canary.service.context_for_key(canary.keys["hr.user"])
    return await server.call_tool("vector_search", {"query": "harbor", **arguments}, caller=caller)


@pytest.mark.asyncio
async def test_vector_search_uses_tenant_top_k_override(canary: CanaryAccess) -> None:
    """The tenant-level ``retrieval.top_k`` override becomes the default ``top_k``."""
    provider, retrieval = FakeConfigProvider(3), RecordingRetrieval(10)

    result = await _search(_server(provider, retrieval, canary), canary)

    passages = result["results"]
    assert retrieval.requests[0].top_k == 3
    assert isinstance(passages, list)
    assert len(passages) <= 3
    assert provider.levels == ["tenant"]


@pytest.mark.asyncio
async def test_default_origin_keeps_mcp_yaml_default(canary: CanaryAccess) -> None:
    """Without a tenant override, the MCP configuration's default applies."""
    retrieval = RecordingRetrieval(10)

    await _search(_server(FakeConfigProvider(None), retrieval, canary), canary)

    assert retrieval.requests[0].top_k == 5


@pytest.mark.asyncio
async def test_explicit_top_k_wins(canary: CanaryAccess) -> None:
    """A ``top_k`` the call names wins over the override."""
    retrieval = RecordingRetrieval(10)

    await _search(_server(FakeConfigProvider(3), retrieval, canary), canary, top_k=8)

    assert retrieval.requests[0].top_k == 8


@pytest.mark.asyncio
async def test_override_clamped_to_policy(canary: CanaryAccess) -> None:
    """An override above the policy ceiling is clamped to it."""
    retrieval = RecordingRetrieval(30)

    await _search(_server(FakeConfigProvider(50), retrieval, canary), canary)

    assert retrieval.requests[0].top_k == 20


@pytest.mark.asyncio
async def test_override_change_applies_without_restart(canary: CanaryAccess) -> None:
    """A changed override applies to the next call without a restart."""
    provider, retrieval = FakeConfigProvider(None), RecordingRetrieval(10)
    server = _server(provider, retrieval, canary)

    await _search(server, canary)
    provider.override = 3
    await _search(server, canary)

    assert [request.top_k for request in retrieval.requests] == [5, 3]


class TenantTopKStore:
    """Settings store holding one tenant-level ``retrieval.top_k`` override."""

    def __init__(self, tenant_id: str, top_k: int) -> None:
        self.snapshot = SettingsSnapshot(tenant_id, 1, {"tenant": {"retrieval.top_k": top_k}})

    async def load(self, tenant_id: str) -> SettingsSnapshot:
        """Return the stored snapshot."""
        del tenant_id
        return self.snapshot

    async def latest_revision(self, tenant_id: str) -> int:
        """Return the snapshot's revision."""
        del tenant_id
        return self.snapshot.revision

    async def ping(self) -> None:
        """Report the store as reachable."""
        return None


class RecordingRetrievalService:
    """Retrieval service that records the ``top_k`` of each call and finds nothing."""

    def __init__(self) -> None:
        self.top_k: list[int] = []

    async def retrieve(
        self, query: str, *, tenant_id: str, top_k: int, **_: object
    ) -> RuntimeRetrievalReport:
        """Record ``top_k`` and return an empty report."""
        del query, tenant_id
        self.top_k.append(top_k)
        diagnostics = RetrievalDiagnostics(
            candidate_hits=0,
            stale_candidates=0,
            unpublished_candidates=0,
            malformed_candidates=0,
            search_window=top_k,
            graph_nodes=0,
            graph_relations=0,
            graph_truncated=False,
            duration_ms=0.0,
        )
        return RuntimeRetrievalReport("retrieval-1", RetrievalLane.HYBRID, (), diagnostics)

    async def aclose(self) -> None:
        """Release nothing; the fake holds no resources."""
        return None


@pytest.mark.asyncio
async def test_server_built_before_the_reader_starts_applies_the_tenant_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, canary: CanaryAccess
) -> None:
    """A registry built before the reader runtime starts still applies the override."""
    monkeypatch.setenv("HARBORRAG_TOOL_EXECUTION_AUDIT_PATH", str(tmp_path / "execution.jsonl"))
    service = RecordingRetrievalService()

    async def connect_retrieval_service(
        _settings: RuntimeSettings, *, access: AccessService | None = None
    ) -> RecordingRetrievalService:
        assert access is runtime.access
        return service

    def build_config_provider(settings: RuntimeSettings, **_: object) -> CachedConfigProvider:
        store = TenantTopKStore("demo", 3)
        registry = registry_for(settings)
        return CachedConfigProvider(store, registry)  # type: ignore[arg-type]  # a read-only store

    monkeypatch.setattr(
        "harborrag_runtime.retrieval.composition.connect_retrieval_service",
        connect_retrieval_service,
    )
    monkeypatch.setattr(
        "harborrag_runtime.composition.config_store.build_config_provider", build_config_provider
    )
    monkeypatch.setattr(
        "harborrag_adapters.repositories.database.control_plane.reader_grants."
        "tables_beyond_reader_grants",
        AsyncMock(return_value=ReaderLoginReach(login=MCP_READER_LOGIN, beyond=())),
    )
    settings = RuntimeSettings(
        control_db_url=SecretStr("postgresql+asyncpg://reader@127.0.0.1:1/control")
    )
    runtime = open_reader_application(settings)
    server = McpServer(
        invoker=runtime.invoker,
        references=runtime.references,
        audit=McpAuditLog(),
        config_provider=runtime.config_provider,
        access=canary.service,
    )
    server.configuration = McpConfigurationStore.load(
        path=PACKAGED_CONFIG, specs=server.catalog_specs(), audit=server.audit
    )

    await runtime.start()
    try:
        await _search(server, canary)
    finally:
        await runtime.aclose()

    assert service.top_k == [3]
