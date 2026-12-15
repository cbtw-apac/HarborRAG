"""The OpenAPI document the API publishes at ``/openapi.json``.

Annotates the document FastAPI generates once per process, without changing any route.
Each ``/v1`` operation's access class, action and lowest grant role come from its entry
in the route registry, the same entry the key check reads. Each one also gets the
``tenant_id`` query parameter the key check reads.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI

from harborrag_app.operations.contract import OPERATIONS, OperationSpec
from harborrag_app.operations.schemas.common import TENANT_QUERY_PARAMETER, Error
from harborrag_core.security.access_rules import required_role

from .auth.access import api_routes
from .auth.tenancy import tenant_query_parameter

_ERROR_REF = {"$ref": "#/components/schemas/Error"}
_STANDARD_ERRORS: dict[int, str] = {
    400: "tenant_required",
    401: "Missing or invalid key (unauthenticated)",
    403: "Role too low (forbidden) or closed under ACL (closed_under_acl)",
    404: "Outside the caller's grants or missing (not_found)",
    429: "Over the rate limit (rate_limited); see Retry-After",
    500: "Unhandled error (internal_error)",
    503: "Permissions unreadable or a dependency down (dependency_unavailable)",
    504: "Past the server deadline (deadline_exceeded)",
}
_FRAMEWORK_SCHEMAS = ("HTTPValidationError", "ValidationError")
_PUBLIC_PREFIX = "/v1/"


def _error_response(description: str) -> dict[str, Any]:
    """One documented error response using the shared schema."""
    return {"description": description, "content": {"application/json": {"schema": _ERROR_REF}}}


def _document_tenant_query(operation: dict[str, Any]) -> None:
    """Add ``?tenant_id`` once, after the operation's path and query parameters."""
    parameters: list[dict[str, Any]] = operation.setdefault("parameters", [])
    if any(
        parameter["name"] == TENANT_QUERY_PARAMETER and parameter["in"] == "query"
        for parameter in parameters
    ):
        return
    position = next(
        (
            index
            for index, parameter in enumerate(parameters)
            if parameter["in"] not in ("path", "query")
        ),
        len(parameters),
    )
    parameters.insert(position, tenant_query_parameter())


def _annotate_operation(operation: dict[str, Any], spec: OperationSpec) -> None:
    """Add the access, the tenant query and every error response an operation can return."""
    operation["x-access"] = spec.access.route_class.value
    operation["x-action"] = spec.access.action.value
    operation["x-min-role"] = required_role(spec.access.action).value
    _document_tenant_query(operation)
    responses: dict[str, Any] = operation.setdefault("responses", {})
    errors = dict(_STANDARD_ERRORS)
    if "requestBody" in operation:
        errors[413] = "Body over the limit (payload_too_large)"
    if "requestBody" in operation or operation.get("parameters"):
        errors[422] = "A field fails validation (validation_error)"
    for code, description in errors.items():
        responses.setdefault(str(code), _error_response(description))
    for status, response in responses.items():
        if int(status) >= 400:
            response["content"] = {"application/json": {"schema": _ERROR_REF}}


def _annotate(schema: dict[str, Any], app: FastAPI) -> None:
    """Annotate every classified ``/v1`` operation and keep only the shared error schemas.

    An unclassified route stays bare; ``route_access_violations`` fails CI on it.
    """
    paths: dict[str, Any] = schema.get("paths", {})
    for route in api_routes(app.routes):
        path = getattr(route, "path_format", None) or route.path
        spec = OPERATIONS.get(route.name)
        if not path.startswith(_PUBLIC_PREFIX) or path not in paths or spec is None:
            continue
        for method in route.methods:
            operation = paths[path].get(method.lower())
            if operation is not None:
                _annotate_operation(operation, spec)
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    for name in _FRAMEWORK_SCHEMAS:
        components.pop(name, None)
    if "Error" not in components:
        error = Error.model_json_schema(ref_template="#/components/schemas/{model}")
        components.update(error.pop("$defs", {}))
        components["Error"] = error


def install_openapi(app: FastAPI) -> None:
    """Make ``app.openapi()`` return the annotated document, built once and cached."""
    generate: Callable[[], dict[str, Any]] = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            _annotate(generate(), app)
        return app.openapi_schema  # type: ignore[return-value]

    app.openapi = openapi  # type: ignore[method-assign]
