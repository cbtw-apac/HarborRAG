"""The Qdrant repository fails with a HarborRAG storage error when Qdrant is down.

The chaos tests exercise startup through the real SDK on loopback. The integration
test interrupts a live Qdrant search and verifies recovery on the same repository.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from urllib.parse import urlsplit

import pytest
from qdrant_client import AsyncQdrantClient

from harborrag_adapters.repositories.errors import (
    HarborStorageAuthorizationError,
    HarborStorageConnectionError,
    HarborStorageError,
    HarborStorageRateLimitError,
    HarborStorageTimeoutError,
)
from harborrag_adapters.repositories.vector.qdrant import (
    QdrantVectorConfig,
    QdrantVectorRepository,
)
from harborrag_core.indexing import SparseVector, VectorIndexRecord, VectorSearchQuery
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessScope
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.net_faults import CuttableTcpProxy, SilentServer
from harborrag_engine.ingestion import EVIDENCE_INDEX, VectorProjectionPolicy
from harborrag_engine.testing.retrieval_fakes import reader_access

pytestmark = [
    pytest.mark.acl,
    pytest.mark.asyncio,
]

TENANT = TenantId("CANARY-TENANT-A")
CONTEXT = StorageOperationContext.for_access(reader_access(TENANT))
DENSE = [1.0, 0.0, 0.0]
POINT_ID = "0c110381-800c-4f97-a8ba-467de0156db3"
REFUSED_URL = "http://127.0.0.1:1"
OPERATION_TIMEOUT_SECONDS = 1.0
"""The client timeout; the client rounds it up to whole seconds."""
REFUSED_BOUND_SECONDS = 1.5
SILENT_FLOOR_SECONDS = 0.9
"""A silent Qdrant fails only once the client timeout has passed, give or take the clock."""
SILENT_BOUND_SECONDS = OPERATION_TIMEOUT_SECONDS + 1.0
CUT_BOUND_SECONDS = OPERATION_TIMEOUT_SECONDS + 0.5


def _repository(url: str, *, namespace_prefix: str = "harborrag") -> QdrantVectorRepository:
    """Return a REST-only repository on ``url``, whose client times out after a second."""
    return QdrantVectorRepository(
        QdrantVectorConfig(
            url=url,
            prefer_grpc=False,
            operation_timeout_seconds=OPERATION_TIMEOUT_SECONDS,
            namespace_prefix=namespace_prefix,
        )
    )


async def _search(repository: QdrantVectorRepository) -> list[str]:
    """Return the IDs a dense search finds under the tenant's whole scope."""
    hits = await repository.search(
        VectorSearchQuery(index_name=EVIDENCE_INDEX, vector=DENSE),
        access=AccessScope.whole_tenant(TENANT),
        context=CONTEXT,
    )
    return [hit.id for hit in hits]


@pytest.mark.chaos
async def test_connect_to_a_refused_qdrant_raises_a_connection_error() -> None:
    """A refused port fails ``connect`` fast with a storage connection error.

    Mutant killed: ``connect`` without the Qdrant error translation, which lets the
    client's own exception out of the adapter at start-up.
    """
    repository = _repository(REFUSED_URL)
    started = time.monotonic()

    with pytest.raises(HarborStorageConnectionError) as raised:
        await repository.connect()

    assert time.monotonic() - started < REFUSED_BOUND_SECONDS
    assert raised.value.context.operation == "connect"
    assert raised.value.__cause__ is not None


@pytest.mark.chaos
async def test_connect_to_a_silent_qdrant_times_out_within_its_timeout() -> None:
    """A Qdrant that accepts and never answers fails ``connect`` as a storage timeout.

    Mutants killed: ``connect`` without the Qdrant error translation; a timeout read as an
    outage, which callers would not tell apart from a refused port.
    """
    async with SilentServer() as server:
        repository = _repository(f"http://127.0.0.1:{server.port}")
        started = time.monotonic()
        with pytest.raises(HarborStorageTimeoutError):
            await repository.connect()
        elapsed = time.monotonic() - started

    assert SILENT_FLOOR_SECONDS <= elapsed < SILENT_BOUND_SECONDS


@pytest.fixture(autouse=True)
def _disable_version_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the SDK's background version probe out of simulated outages and proxy cuts."""
    monkeypatch.setattr(
        "harborrag_adapters.repositories.vector.qdrant.client.AsyncQdrantClient",
        partial(AsyncQdrantClient, check_compatibility=False),
    )


@pytest.mark.chaos
@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (401, b"", HarborStorageAuthorizationError),
        (403, b"", HarborStorageAuthorizationError),
        (429, b"", HarborStorageRateLimitError),
        (429, b"Retry-After: 10\r\n", HarborStorageRateLimitError),
    ],
    ids=["unauthorized", "forbidden", "rate-limit", "retry-after"],
)
async def test_connect_translates_http_refusals(
    status: int, headers: bytes, expected: type[HarborStorageError]
) -> None:
    """Use the real SDK, which raises a separate error for a rate limit with Retry-After."""

    async def refuse(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        body = b'{"status":{"error":"private response"}}'
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                f"HTTP/1.1 {status} Refused\r\nContent-Length: {len(body)}\r\n".encode("ascii")
                + headers
                + b"Content-Type: application/json\r\nConnection: close\r\n\r\n"
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(refuse, "127.0.0.1", 0) as server:
        repository = _repository(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        with pytest.raises(expected) as raised:
            await repository.connect()

    assert raised.value.context.operation == "connect"
    assert raised.value.context.retryable is (expected is HarborStorageRateLimitError)
    assert "private response" not in str(raised.value)
    if headers:
        assert raised.value.context.metadata["retry_after_seconds"] == 10


@asynccontextmanager
async def _evidence_index(url: str, namespace_prefix: str) -> AsyncIterator[None]:
    """Create the tenant's evidence index on an unproxied repository; delete it after.

    The repository keeps the default operation timeout, since creating a collection and its
    payload indexes can take several seconds.
    """
    setup = QdrantVectorRepository(
        QdrantVectorConfig(url=url, prefer_grpc=False, namespace_prefix=namespace_prefix)
    )
    await setup.connect()
    try:
        spec = VectorProjectionPolicy(dimension=len(DENSE)).index(EVIDENCE_INDEX, tenant_id=TENANT)
        await setup.ensure_index(spec, context=CONTEXT)
        point = VectorIndexRecord(
            id=POINT_ID,
            tenant_id=TENANT,
            vector=DENSE,
            sparse_vector=SparseVector(indices=[1], values=[1.0]),
            payload=SourceLabels(TENANT, "prj_live", "src_live").payload(),
        )
        await setup.upsert_records(EVIDENCE_INDEX, [point], context=CONTEXT)
        yield
    finally:
        try:
            await setup.delete_index(EVIDENCE_INDEX, context=CONTEXT)
        finally:
            await setup.close()


@pytest.mark.integration
async def test_qdrant_search_recovers_after_a_cut(acl_qdrant_url: str) -> None:
    """A cut interrupts a real response and refuses new searches until the proxy returns."""
    upstream = urlsplit(acl_qdrant_url)
    assert upstream.hostname is not None
    namespace_prefix = f"acl_{secrets.token_hex(6)}"
    async with (
        _evidence_index(acl_qdrant_url, namespace_prefix),
        CuttableTcpProxy(upstream.hostname, upstream.port or 6333) as proxy,
    ):
        repository = _repository(proxy.url_for(acl_qdrant_url), namespace_prefix=namespace_prefix)
        await repository.connect()
        try:
            assert await _search(repository) == [POINT_ID]
            held = proxy.hold_replies()
            pending = asyncio.create_task(_search(repository))
            try:
                await asyncio.wait_for(held.wait(), timeout=OPERATION_TIMEOUT_SECONDS)
                await proxy.cut()
                with pytest.raises(HarborStorageConnectionError) as interrupted:
                    await pending
                assert interrupted.value.context.operation == "search"
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            started = time.monotonic()
            with pytest.raises(HarborStorageConnectionError) as raised:
                await _search(repository)
            elapsed = time.monotonic() - started
            await proxy.restore()
            assert await _search(repository) == [POINT_ID]
        finally:
            await repository.close()

    assert raised.value.context.operation == "search"
    assert elapsed < CUT_BOUND_SECONDS
