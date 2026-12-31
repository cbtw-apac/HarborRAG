"""A store that is down or refuses HarborRAG's login answers 503 dependency_unavailable."""

from __future__ import annotations

from typing import Any

import grpc
import httpx
import pytest
from asyncpg.exceptions import InvalidPasswordError
from botocore.exceptions import EndpointConnectionError
from fastapi import FastAPI
from fastapi.testclient import TestClient
from grpc.aio import AioRpcError, Metadata
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from redis.exceptions import AuthenticationError as RedisAuthenticationError
from redis.exceptions import ConnectionError as RedisConnectionError

from harborrag_adapters.repositories.errors import StorageErrorContext
from harborrag_adapters.repositories.graph.falkordb import client as falkordb_client_module
from harborrag_adapters.repositories.graph.falkordb.client import FalkorDBClient
from harborrag_adapters.repositories.object_store.s3.config import S3ObjectStoreConfig
from harborrag_adapters.repositories.object_store.s3.repository import S3ObjectStore
from harborrag_adapters.repositories.policies.tenancy import ensure_tenant
from harborrag_adapters.repositories.vector.qdrant.config import QdrantVectorConfig
from harborrag_adapters.repositories.vector.qdrant.repository import QdrantVectorRepository
from harborrag_app.api.errors import register_error_handlers
from harborrag_app.operations import error_body
from harborrag_core.storage import StorageFamily, StorageOperationContext

pytestmark = pytest.mark.unit

CONTEXT = StorageOperationContext.system(tenant_id="acme")
VENDOR_TEXT = "refused key-canary-0001 at qdrant.invalid"


def _http(status: int) -> UnexpectedResponse:
    return UnexpectedResponse(status, VENDOR_TEXT, VENDOR_TEXT.encode(), httpx.Headers())


def _grpc(code: grpc.StatusCode) -> AioRpcError:
    return AioRpcError(code, Metadata(), Metadata(), details=VENDOR_TEXT)


class _Down:
    """A vendor client whose every call fails with one error."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def __getattr__(self, name: str) -> Any:
        async def fail(*args: Any, **kwargs: Any) -> Any:
            raise self.error

        return fail


class _Holder:
    """Database client wrapper exposing the vendor client as ``raw``."""

    def __init__(self, raw: _Down) -> None:
        self.raw = raw
        self.graph = raw


async def _qdrant_outage(error: Exception) -> BaseException:
    repository = QdrantVectorRepository(
        QdrantVectorConfig(url="http://qdrant.invalid", allow_insecure_remote=True),
        client=_Holder(_Down(error)),  # type: ignore[arg-type]
    )
    with pytest.raises(Exception) as caught:
        await repository.index_exists("docs", context=CONTEXT)
    return caught.value


async def _s3_outage(error: Exception) -> BaseException:
    store = S3ObjectStore(S3ObjectStoreConfig(), client=_Holder(_Down(error)))  # type: ignore[arg-type]
    with pytest.raises(Exception) as caught:
        await store.head("bucket", "docs/a.txt", context=CONTEXT)
    return caught.value


async def _falkordb_outage(error: Exception, monkeypatch: pytest.MonkeyPatch) -> BaseException:
    monkeypatch.setattr(falkordb_client_module, "FalkorDB", lambda **_: _Holder(_Down(error)))
    client = FalkorDBClient(
        host="falkordb.invalid",
        port=6379,
        username=None,
        password=None,
        graph_name="harborrag",
        ssl=False,
        max_connections=1,
        connect_timeout_seconds=1,
        operation_timeout_seconds=1,
    )
    client._database = _Holder(_Down(error))
    client._graph = _Down(error)
    with pytest.raises(Exception) as caught:
        await client.read("MATCH (n) RETURN n", {})
    return caught.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        AioRpcError(grpc.StatusCode.UNAVAILABLE, Metadata(), Metadata(), details="refused"),
        ResponseHandlingException(httpx.ConnectError("refused")),
    ],
)
async def test_error_body_for_a_qdrant_outage_is_dependency_unavailable(error: Exception) -> None:
    body = error_body(await _qdrant_outage(error))

    assert (body.status, body.code) == (503, "dependency_unavailable")


@pytest.mark.asyncio
async def test_error_body_for_an_object_store_outage_is_dependency_unavailable() -> None:
    outage = await _s3_outage(EndpointConnectionError(endpoint_url="http://rustfs.invalid"))

    body = error_body(outage)

    assert (body.status, body.code) == (503, "dependency_unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [RedisConnectionError("refused"), RedisAuthenticationError("WRONGPASS")]
)
async def test_error_body_for_a_graph_outage_is_dependency_unavailable(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A lost or refused FalkorDB login is a 503 that names ``graph``, its public name.

    Mutant killed: the dependency read from the traceback alone, whose ``redis`` frames name
    a graph outage ``redis``.
    """
    body = error_body(await _falkordb_outage(error, monkeypatch))

    assert (body.status, body.code) == (503, "dependency_unavailable")
    assert body.details == {"dependency": "graph"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _http(401),
        _http(403),
        _grpc(grpc.StatusCode.UNAUTHENTICATED),
        _grpc(grpc.StatusCode.PERMISSION_DENIED),
        _http(503),
        _http(429),
        _grpc(grpc.StatusCode.RESOURCE_EXHAUSTED),
        _grpc(grpc.StatusCode.INTERNAL),
        _grpc(grpc.StatusCode.UNKNOWN),
    ],
    ids=[
        "http-401",
        "http-403",
        "grpc-unauthenticated",
        "grpc-denied",
        "http-503",
        "http-429",
        "grpc-exhausted",
        "grpc-internal",
        "grpc-unknown",
    ],
)
async def test_qdrant_down_or_refusing_the_key_answers_503_over_http(error: Exception) -> None:
    """A refused key or a busy server answers like an outage: ``503`` naming ``qdrant``.

    Mutants killed: a refused key, a rate limit or a gRPC server error left to an error the
    catalogue does not know, which answers ``500 internal_error``; the vendor's answer copied
    into the response.
    """
    app = FastAPI()
    register_error_handlers(app)
    failure = await _qdrant_outage(error)

    @app.get("/v1/probe")
    def probe() -> None:
        raise failure

    response = TestClient(app, raise_server_exceptions=False).get("/v1/probe")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "dependency_unavailable"
    assert response.json()["error"]["details"] == {"dependency": "qdrant"}
    assert "key-canary-0001" not in response.text
    assert "qdrant.invalid" not in response.text


def test_postgres_refusing_harborrags_password_names_postgres() -> None:
    """A refused database password is a 503 that names ``postgres``, never the login.

    asyncpg raises it as its own error, outside its connection errors. Mutant killed: only
    lost connections named, which answers a changed password with ``500 internal_error``.
    """
    error = InvalidPasswordError('password authentication failed for user "acme_login"')

    body = error_body(error)

    assert (body.status, body.code) == (503, "dependency_unavailable")
    assert body.details == {"dependency": "postgres"}
    assert "acme_login" not in body.message


@pytest.mark.parametrize("backend", ["qdrant", "falkordb"])
def test_a_record_of_another_tenant_stays_an_internal_error(backend: str) -> None:
    """The cross-tenant record guard is a HarborRAG bug, not an outage, so it stays a 500.

    Mutants killed: the guard raising the refused-credentials error; the dependency named
    from any storage error's backend, which turns this 500 into a 503.
    """
    error_context = StorageErrorContext(
        family=StorageFamily.VECTOR, backend=backend, instance_name="docs", operation="upsert"
    )
    with pytest.raises(Exception) as caught:
        ensure_tenant("other-tenant", CONTEXT, error_context=error_context)

    body = error_body(caught.value)

    assert (body.status, body.code) == (500, "internal_error")
    assert body.details is None
