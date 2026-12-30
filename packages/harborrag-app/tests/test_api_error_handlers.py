"""Every HarborError maps to one enveloped HTTP response with a catalog code."""

import logging
from typing import Annotated

import pytest
from fastapi import FastAPI, Header, Query
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from harborrag_app.api.errors import register_error_handlers
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborCapabilityError,
    HarborConfigurationError,
    HarborConflictError,
    HarborDeadlineExceeded,
    HarborError,
    HarborNoIndexedContentError,
    HarborNotFoundError,
    HarborRateLimitError,
    HarborSecretDecryptionError,
    HarborSecurityError,
    HarborUnavailableError,
    HarborValidationError,
    KeyChecksBusyError,
)

CASES = [
    (HarborValidationError("bad"), 422, "validation_error"),
    (HarborNotFoundError("missing"), 404, "not_found"),
    (HarborConflictError("clash"), 409, "invalid_state"),
    (HarborNoIndexedContentError("empty"), 409, "no_indexed_content"),
    (HarborAuthError("no token"), 401, "unauthenticated"),
    (HarborAuthError("wrong role", forbidden=True), 403, "forbidden"),
    (HarborCapabilityError("nope"), 501, "not_supported"),
    (HarborSecurityError("denied"), 403, "forbidden"),
    (HarborDeadlineExceeded("slow"), 504, "deadline_exceeded"),
    (HarborConfigurationError("broken"), 500, "internal_error"),
    (HarborRateLimitError("slow down"), 429, "rate_limited"),
    (HarborUnavailableError("down"), 503, "dependency_unavailable"),
    (HarborSecretDecryptionError("cannot decrypt"), 500, "internal_error"),
]


def _app_raising(exc: Exception) -> TestClient:
    """Build a throwaway FastAPI app whose /boom route
    raises `exc` with the production error handlers registered."""
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/boom")
    def boom() -> None:
        raise exc

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.blackbox
@pytest.mark.parametrize(("exc", "status", "code"), CASES, ids=[c[2] + str(c[1]) for c in CASES])
def test_harbor_errors_are_enveloped(exc: HarborError, status: int, code: str) -> None:
    """Each HarborError subclass maps to its planned HTTP status and the standard
    {"error": {code, message, details, trace_id}} envelope."""
    response = _app_raising(exc).get("/boom")
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == code
    assert body["error"]["message"]
    assert "details" in body["error"]
    assert body["error"]["trace_id"] == response.headers["x-trace-id"]


@pytest.mark.blackbox
def test_unhandled_exception_is_enveloped_generic_and_logged(caplog) -> None:
    """Non-Harbor Exceptions return an enveloped 500 whose message
    leaks no internal detail."""
    with caplog.at_level("ERROR", logger="harborrag.app.api.errors"):
        response = _app_raising(RuntimeError("secret internals")).get("/boom")
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "internal_error"
    assert "secret internals" not in body["error"]["message"]
    assert "Unhandled API exception" in caplog.text
    assert "path=/boom" in caplog.text


@pytest.mark.blackbox
def test_rate_limit_error_includes_retry_after_header() -> None:
    response = _app_raising(HarborRateLimitError("slow down", retry_after_seconds=7)).get("/boom")

    assert response.status_code == 429
    assert response.headers["retry-after"] == "7"
    assert response.json()["error"]["details"] == {"retry_after_seconds": 7}


@pytest.mark.blackbox
@pytest.mark.parametrize(
    ("error", "retry_after", "level"),
    [
        (KeyChecksBusyError("too many key checks are waiting"), "1", logging.WARNING),
        (HarborAuthorizationUnavailableError("permission store down"), None, logging.ERROR),
    ],
    ids=["key-checks-busy", "store-down"],
)
def test_a_key_check_shed_under_load_says_when_to_retry_and_logs_no_traceback(
    caplog: pytest.LogCaptureFixture, error: HarborError, retry_after: str | None, level: int
) -> None:
    """A flood of invented keys costs one short log line each; a real outage keeps its traceback.

    Mutant killed: both handled alike, so a flood fills the log with tracebacks and a client
    with a valid key is not told when to send it again.
    """
    with caplog.at_level(logging.WARNING, logger="harborrag.app.api.errors"):
        response = _app_raising(error).get("/boom")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "dependency_unavailable"
    assert response.headers.get("retry-after") == retry_after
    [record] = [entry for entry in caplog.records if entry.name == "harborrag.app.api.errors"]
    assert record.levelno == level
    assert (record.exc_info is None) == (level == logging.WARNING)


class _Part(BaseModel):
    """A nested object whose field is named like a place a request value comes from."""

    model_config = ConfigDict(extra="forbid")

    body: int


class _SourceNames(BaseModel):
    """A body whose fields are named like the places a request value comes from."""

    model_config = ConfigDict(extra="forbid")

    query: str
    path: _Part | None = None
    header: list[_Part] = []


@pytest.mark.blackbox
@pytest.mark.parametrize(
    ("url", "headers", "body", "field"),
    [
        ("/1", {}, {}, "query"),
        ("/1", {}, {"query": "x", "path": {"body": "no"}}, "path.body"),
        ("/1", {}, {"query": "x", "header": [{"body": 1}, {"body": "no"}]}, "header.1.body"),
        ("/1", {}, {"query": "x", "path": {"body": 1, "made-up": 1}}, "path"),
        ("/1", {}, {"query": "x", "made-up": 1}, "body"),
        ("/1", {}, None, "body"),
        ("/no", {}, {"query": "x"}, "path"),
        ("/1?query=no", {}, {"query": "x"}, "query"),
        ("/1", {"header": "no"}, {"query": "x"}, "header"),
    ],
    ids=[
        "body-field",
        "nested-field",
        "list-item",
        "unknown-key-in-a-nested-field",
        "unknown-key",
        "missing-body",
        "path-parameter",
        "query-parameter",
        "header-parameter",
    ],
)
def test_a_field_named_like_a_value_source_keeps_its_name(
    url: str, headers: dict[str, str], body: object, field: str
) -> None:
    """Only the first part of a location says where the value came from.

    Mutant killed: every part with such a name dropped, so a search without its ``query``
    is told that the ``body`` is missing.
    """
    app = FastAPI()
    register_error_handlers(app)

    @app.post("/{path}")
    def accept(
        path: int,
        body: _SourceNames,
        query: Annotated[int, Query()] = 1,
        header: Annotated[int, Header()] = 1,
    ) -> None:
        """Accept every well-formed request."""

    response = TestClient(app).post(url, headers=headers, json=body)

    assert response.status_code == 422
    assert [detail["field"] for detail in response.json()["error"]["details"]] == [field]
