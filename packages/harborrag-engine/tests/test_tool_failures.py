"""The failure payload a tool returns, and the access decisions it raises instead."""

from __future__ import annotations

import logging

import pytest

from harborrag_core.contracts.errors import (
    GraphSearchClosedError,
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborDeadlineExceeded,
    HarborNoIndexedContentError,
    HarborNotFoundError,
    HarborUnavailableError,
)
from harborrag_engine.tools.failures import SERVER_SIDE_ERROR_CODES, ToolErrorCode
from harborrag_engine.tools.vector_search import VectorSearchTool

pytestmark = pytest.mark.unit

ARGUMENTS = {"tenant_id": "tenant-1", "query": "release notes"}


class _Reader:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def search(self, request: object) -> object:
        del request
        raise self._error


@pytest.mark.asyncio
async def test_a_tenant_with_nothing_ingested_is_told_so_and_logged_without_a_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An empty index is the caller's news, logged as a warning without a traceback."""
    caplog.set_level(logging.DEBUG, logger="harborrag.engine.tools.vector_search")
    error = HarborNoIndexedContentError(
        "No content has been ingested yet, so there is nothing to search"
    )

    result = await VectorSearchTool(reader=_Reader(error)).call(ARGUMENTS, principal_id="reader-1")  # type: ignore[arg-type]

    assert result == {
        "ok": False,
        "error": "No content has been ingested yet, so there is nothing to search",
        "error_code": "no_indexed_content",
    }
    (record,) = caplog.records
    assert (record.levelno, record.exc_info) == (logging.WARNING, None)
    assert record.__dict__["error_type"] == "HarborNoIndexedContentError"


@pytest.mark.asyncio
async def test_a_store_failure_is_a_server_side_backend_failure() -> None:
    """A store failure is a generic, server-side backend failure."""
    result = await VectorSearchTool(reader=_Reader(ConnectionError("qdrant:6334 refused"))).call(  # type: ignore[arg-type]
        ARGUMENTS, principal_id="reader-1"
    )

    assert result == {
        "ok": False,
        "error": "vector retrieval backend failed",
        "error_code": "backend_unavailable",
    }
    assert ToolErrorCode.BACKEND_UNAVAILABLE in SERVER_SIDE_ERROR_CODES
    assert ToolErrorCode.NO_INDEXED_CONTENT not in SERVER_SIDE_ERROR_CODES


@pytest.mark.asyncio
async def test_a_timeout_the_caller_cannot_narrow_is_a_server_side_backend_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A deadline the caller cannot narrow is the backend's failure, logged as a warning."""
    caplog.set_level(logging.DEBUG, logger="harborrag.engine.tools.vector_search")
    error = HarborDeadlineExceeded("graph observation exceeded its deadline")

    result = await VectorSearchTool(reader=_Reader(error)).call(ARGUMENTS, principal_id="reader-1")  # type: ignore[arg-type]

    assert result == {
        "ok": False,
        "error": "vector retrieval backend failed",
        "error_code": "backend_unavailable",
    }
    (record,) = caplog.records
    assert (record.levelno, record.exc_info) == (logging.WARNING, None)


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(HarborAuthorizationUnavailableError("store down"), id="unavailable"),
        pytest.param(HarborNotFoundError("not found"), id="not_found"),
        pytest.param(HarborAuthError("forbidden", forbidden=True), id="forbidden"),
        pytest.param(GraphSearchClosedError("graph search is closed"), id="graph_closed"),
    ],
)
async def test_tool_failure_re_raises_access_decisions(error: Exception) -> None:
    """An access decision leaves the tool unchanged, for the transport to report.

    Kills: a permission outage or a refusal reported as ``backend_unavailable``.
    """
    with pytest.raises(type(error)) as raised:
        await VectorSearchTool(reader=_Reader(error)).call(ARGUMENTS, principal_id="reader-1")  # type: ignore[arg-type]

    assert raised.value is error


@pytest.mark.acl
@pytest.mark.asyncio
async def test_tool_failure_keeps_backend_unavailable_for_store_outages() -> None:
    """A store outage that is not a permission outage stays the backend's failure.

    Kills: every unavailable error re-raised as if it were a permission outage.
    """
    result = await VectorSearchTool(reader=_Reader(HarborUnavailableError("qdrant down"))).call(  # type: ignore[arg-type]
        ARGUMENTS, principal_id="reader-1"
    )

    assert result == {
        "ok": False,
        "error": "vector retrieval backend failed",
        "error_code": "backend_unavailable",
    }
