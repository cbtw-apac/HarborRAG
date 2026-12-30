"""The handlers that answer every failure with one error envelope.

Services own the exceptions they raise, and these handlers only map them. The handler of
HarborRAG errors also notes an access refusal on the request's access decision record. A
validation failure never repeats a submitted value or an unknown key.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any, NamedTuple

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from harborrag_app.operations.errors import catalog_code, error_body
from harborrag_app.operations.schemas.common import TENANT_QUERY_PARAMETER, Error
from harborrag_core.contracts.errors import (
    HarborError,
    HarborRateLimitError,
    HarborValidationError,
    KeyChecksBusyError,
)
from harborrag_engine.security.decision import note_invalid_request, note_refusal

from .auth.tenancy import TENANT_HEADER
from .middleware import TRACE_HEADER, current_trace_id

logger = logging.getLogger("harborrag.app.api.errors")

_AUTHENTICATE = 'Bearer realm="harborrag"'
_VALUE_SOURCES = frozenset({"body", "query", "path", "header"})
_UNKNOWN_FIELD = "extra_forbidden"
"""Pydantic's error type for a key the request model does not define."""
_UNKNOWN_FIELD_ISSUE = "unknown field"
_TENANT_FIELDS = frozenset({TENANT_HEADER, TENANT_QUERY_PARAMETER})


def documented_error_responses(
    descriptions: Mapping[int, str],
) -> dict[int | str, dict[str, Any]]:
    """Build OpenAPI entries for error responses that use the shared ``Error`` schema."""
    return {
        status_code: {"model": Error, "description": description}
        for status_code, description in descriptions.items()
    }


def error_envelope(request: Request, code: str, message: str, details: object) -> dict[str, object]:
    """Build the error envelope for ``request``."""
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details or None,
            "trace_id": current_trace_id(request),
        }
    }


class _Body(NamedTuple):
    code: str
    message: str
    details: object = None


def _respond(
    request: Request,
    status: int,
    body: _Body,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Answer with the envelope and the trace header, whichever middleware runs."""
    response_headers = {TRACE_HEADER: current_trace_id(request), **(headers or {})}
    if status == HTTPStatus.UNAUTHORIZED:
        response_headers.setdefault("WWW-Authenticate", _AUTHENTICATE)
    return JSONResponse(
        status_code=status,
        content=error_envelope(request, *body),
        headers=response_headers,
    )


def _named_parts(location: tuple[object, ...]) -> list[str]:
    """Return the parts of a location that name fields, without where the value came from.

    Only the first part says that. A field further on may have the same name, such as the
    ``query`` of a search.
    """
    named = location[1:] if location and location[0] in _VALUE_SOURCES else location
    return [str(part) for part in named]


def _field_of(location: tuple[object, ...], kind: str) -> str:
    """The dotted field a validation error names; ``body`` for an unparsable body.

    An unknown field is named by its parent, such as ``body``, never by its own key, so
    the response never repeats a name the caller made up.
    """
    if kind == "json_invalid":
        return "body"
    if kind != _UNKNOWN_FIELD:
        return ".".join(_named_parts(location)) or "body"
    parent = location[:-1]
    return ".".join(_named_parts(parent)) or (str(parent[0]) if parent else "body")


def _validation_details(exc: RequestValidationError) -> list[dict[str, str]]:
    """Every failing field of a request as ``{field, issue}``, each pair listed once.

    An unknown field gets the fixed issue ``_UNKNOWN_FIELD_ISSUE``. No issue holds a
    submitted value.
    """
    details: list[dict[str, str]] = []
    for error in exc.errors():
        kind = str(error.get("type"))
        issue = _UNKNOWN_FIELD_ISSUE if kind == _UNKNOWN_FIELD else str(error["msg"])
        detail = {"field": _field_of(tuple(error["loc"]), kind), "issue": issue}
        if detail not in details:
            details.append(detail)
    return details


def _retry_headers(exc: HarborError) -> dict[str, str]:
    """Return ``Retry-After`` for an error that knows when to try again, else no header."""
    if isinstance(exc, KeyChecksBusyError):
        return {"Retry-After": str(exc.retry_after_seconds)}
    if isinstance(exc, HarborRateLimitError):
        return {"Retry-After": str(exc.details["retry_after_seconds"])}
    return {}


def _schedule_write(request: Request) -> bool:
    """Whether this request is a schedule create or patch."""
    route = request.scope.get("route")
    path = getattr(route, "path_format", None)
    return (request.method, path) in {
        ("POST", "/admin/schedules"),
        ("PATCH", "/admin/schedules/{schedule_id}"),
    }


def _names_tenant(exc: HarborValidationError) -> bool:
    """Whether the key check refused the tenant the request names, on any route."""
    return exc.details.get("field") in _TENANT_FIELDS


def _only_in_body(exc: RequestValidationError) -> bool:
    """Whether every failing field is in the body, none in the path, query or headers."""
    return all(error["loc"][0] == "body" for error in exc.errors())


def register_error_handlers(app: FastAPI) -> None:
    """Attach the handlers that turn every failure into the error envelope."""

    @app.exception_handler(HarborError)
    async def _harbor_error(request: Request, exc: HarborError) -> JSONResponse:
        """Envelope a ``HarborError`` with its mapped status and catalog code.

        An access error is first noted as the request's refusal, and a validation error as
        an invalid request. The handler reads the error itself, so a backend outage that
        also answers 503 is not taken for a refusal. A key check that was shed under load is
        logged as one warning, because anyone can cause many with invented keys.
        """
        note_refusal(exc)
        if isinstance(exc, HarborValidationError):
            note_invalid_request()
        body = error_body(exc)
        if isinstance(exc, KeyChecksBusyError):
            logger.warning("HTTP request refused: too many key checks are waiting")
        elif body.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            logger.exception("%s returned as %s", type(exc).__name__, body.status)
        status = body.status
        if (
            isinstance(exc, HarborValidationError)
            and _schedule_write(request)
            and not _names_tenant(exc)
        ):
            status = HTTPStatus.BAD_REQUEST
        answer = _Body(body.code, body.message, body.details)
        return _respond(request, status, answer, _retry_headers(exc))

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        """Envelope request validation failures as ``422 validation_error``.

        A schedule create or patch answers 400 when only its body is at fault.
        """
        note_invalid_request()
        body = _Body("validation_error", "Request validation failed", _validation_details(exc))
        bad_schedule = _schedule_write(request) and _only_in_body(exc)
        return _respond(request, 400 if bad_schedule else 422, body)

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """Envelope framework HTTP errors such as an unknown route or a wrong method."""
        body = _Body(catalog_code(exc.status_code), str(exc.detail))
        return _respond(request, exc.status_code, body, exc.headers)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        """Envelope a lost dependency as ``503``, anything else as a generic ``500``."""
        logger.exception(
            "Unhandled API exception trace_id=%s method=%s path=%s",
            current_trace_id(request),
            request.method,
            request.url.path,
            exc_info=exc,
        )
        body = error_body(exc)
        return _respond(request, body.status, _Body(body.code, body.message, body.details))
