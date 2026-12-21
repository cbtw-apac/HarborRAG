"""The FalkorDB client: a refused connect is transient, and a read can carry a time limit."""

from __future__ import annotations

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from harborrag_adapters.repositories.errors import HarborStorageConnectionError
from harborrag_adapters.repositories.graph.falkordb import client as falkordb_client_module
from harborrag_adapters.repositories.graph.falkordb.client import FalkorDBClient

from .fakes import FakeQueryResult, FalkorDBWithGraph, client_kwargs

pytestmark = pytest.mark.unit


class _RefusingFalkorDB:
    """Vendor client whose constructor fails as a refused cluster probe does.

    Args:
        **options: Connection options, ignored.
    """

    def __init__(self, **options: object) -> None:
        del options
        raise RedisConnectionError("Error 111 connecting to 127.0.0.1:1. Connection refused.")


class _LimitRecordingGraph:
    """Vendor graph that records the time limit each read-only query was sent with.

    Attributes:
        limits: Limits seen, in milliseconds; a query sent with none adds ``"absent"``.
    """

    limits: list[int | str]

    def __init__(self) -> None:
        self.limits = []

    async def ro_query(
        self, statement: str, params: dict[str, object], **options: int
    ) -> FakeQueryResult:
        """Record the ``timeout`` option, or its absence, and answer no rows."""
        del statement, params
        self.limits.append(options.get("timeout", "absent"))
        return FakeQueryResult([], [])


@pytest.mark.asyncio
async def test_connect_translates_a_refused_vendor_constructor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal raised while the vendor client is built surfaces as a retryable error.

    Kills the mutant that builds the vendor client outside ``_translated``: the raw redis
    error then escapes, and the engine cannot classify it as transient (ERR-1).
    """
    monkeypatch.setattr(falkordb_client_module, "FalkorDB", _RefusingFalkorDB)
    client = FalkorDBClient(**client_kwargs())

    with pytest.raises(HarborStorageConnectionError) as refused:
        await client.connect()

    assert refused.value.context.operation == "connect"
    assert refused.value.context.retryable
    assert isinstance(refused.value.__cause__, RedisConnectionError)


def test_operation_timeout_is_reported_in_milliseconds() -> None:
    """The configured operation timeout, the socket timeout, is reported in milliseconds.

    Kills the mutant that reports a fixed limit, so label reads would stop at a time the
    operator cannot change, and the socket and the query limit would disagree.
    """
    client = FalkorDBClient(**client_kwargs(operation_timeout_seconds=12.5))

    assert client.operation_timeout_ms == 12_500


@pytest.mark.asyncio
async def test_read_sends_its_time_limit_and_no_limit_when_none_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read with ``timeout_ms`` sends it as the query's limit; a plain read sends none.

    Kills the mutant that drops ``timeout_ms`` on its way to the vendor call, which leaves
    every label read at FalkorDB's default 1 s limit. A plain read sends no limit, so the
    server's own setting still applies to every other reader.
    """
    monkeypatch.setattr(falkordb_client_module, "FalkorDB", FalkorDBWithGraph)
    client = FalkorDBClient(**client_kwargs())
    await client.connect()
    graph = _LimitRecordingGraph()
    monkeypatch.setattr(client, "_graph", graph)

    await client.read("MATCH (n) RETURN count(n) AS records", {}, timeout_ms=120_000)
    await client.read("MATCH (n) RETURN count(n) AS records", {})

    assert graph.limits == [120_000, "absent"]
