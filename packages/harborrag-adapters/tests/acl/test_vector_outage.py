"""The Qdrant repository fails with a HarborRAG storage error when Qdrant is down.

A refused or silent Qdrant, or one that refuses the API key, fails ``connect``, where the
client checks the server. A Qdrant cut after a search has run fails the next search. Each
case asserts the exact storage error, never an empty result. The ``chaos`` tests need no service; the cut needs a Qdrant
server behind a proxy, so it is ``integration``.
"""

from __future__ import annotations

import asyncio
import secrets
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import pytest

from harborrag_adapters.repositories.errors import (
    HarborStorageAuthorizationError,
    HarborStorageConnectionError,
    HarborStorageTimeoutError,
)
from harborrag_adapters.repositories.vector.qdrant import (
    QdrantVectorConfig,
    QdrantVectorRepository,
)
from harborrag_core.indexing import VectorSearchQuery
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessScope
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.net_faults import CuttableTcpProxy, SilentServer
from harborrag_engine.ingestion import EVIDENCE_INDEX, VectorProjectionPolicy
from harborrag_engine.testing.retrieval_fakes import reader_access

pytestmark = [
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.filterwarnings("ignore:Failed to obtain server version:UserWarning"),
]

TENANT = TenantId("CANARY-CBTW")
CONTEXT = StorageOperationContext.for_access(reader_access(TENANT))
DENSE = [1.0, 0.0, 0.0]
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


async def _search(repository: QdrantVectorRepository) -> object:
    """Run a dense search of the tenant's evidence index under its whole scope."""
    return await repository.search(
        VectorSearchQuery(index_name=EVIDENCE_INDEX, vector=DENSE),
        access=AccessScope.whole_tenant(TENANT),
        context=CONTEXT,
    )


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


UNAUTHORIZED_REPLY = (
    b"HTTP/1.1 401 Unauthorized\r\ncontent-type: application/json\r\n"
    b"content-length: 2\r\nconnection: close\r\n\r\n{}"
)
"""What a Qdrant that refuses the API key answers to every request."""
VERSION_CHECK = "_check_compatibility"
"""The target name in the thread the Qdrant client starts to check the server's version."""
VERSION_CHECK_WAIT_SECONDS = 5.0


async def _refuse_the_key(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Answer one request with 401 and close the connection."""
    await reader.read(65536)
    writer.write(UNAUTHORIZED_REPLY)
    await writer.drain()
    writer.close()


async def _wait_for_version_checks() -> None:
    """Wait for the Qdrant client's version-check threads, so their warning stays in the test."""
    checks = [thread for thread in threading.enumerate() if VERSION_CHECK in thread.name]
    for thread in checks:
        await asyncio.to_thread(thread.join, VERSION_CHECK_WAIT_SECONDS)


@pytest.mark.chaos
async def test_connect_with_a_refused_api_key_raises_an_authorization_error() -> None:
    """A Qdrant that answers 401 fails ``connect`` with a storage authorization error.

    A wrong API key is a permanent failure, so it must not read as an outage either.

    Mutant killed: 401 and 403 left out of the Qdrant translation, which lets the client's
    own exception out of the adapter at start-up.
    """
    server = await asyncio.start_server(_refuse_the_key, "127.0.0.1", 0)
    try:
        repository = _repository(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        with pytest.raises(HarborStorageAuthorizationError) as raised:
            await repository.connect()
        await _wait_for_version_checks()
    finally:
        server.close()
        await server.wait_closed()

    assert raised.value.context.operation == "connect"
    assert raised.value.context.retryable is False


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
        yield
    finally:
        try:
            await setup.delete_index(EVIDENCE_INDEX, context=CONTEXT)
        finally:
            await setup.close()


@pytest.mark.integration
async def test_search_after_a_qdrant_cut_raises(acl_qdrant_url: str) -> None:
    """A search after Qdrant is cut fails with a storage connection error, not no hits.

    One search through the proxy runs first, so the cut lands on a working client. The
    index is created and deleted on a second, unproxied repository.

    Mutant killed: a search that answers an empty list when Qdrant cannot be reached.
    """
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
            before = await _search(repository)
            await proxy.cut()
            started = time.monotonic()
            with pytest.raises(HarborStorageConnectionError) as raised:
                await _search(repository)
            elapsed = time.monotonic() - started
            await proxy.restore()
        finally:
            await repository.close()

    assert before == []
    assert raised.value.context.operation == "search"
    assert elapsed < CUT_BOUND_SECONDS
