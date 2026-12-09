"""Shared strict input helpers for tenant-scoped retrieval tools."""

from __future__ import annotations

import math
from collections.abc import Mapping

from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessContext
from harborrag_engine.security.access_admin_inputs import MAX_TENANT_ID_LENGTH

from .context import current_invocation
from .failures import ToolErrorCode


def text(arguments: Mapping[str, object], name: str) -> str:
    """Return the required argument ``name`` stripped, refusing a missing or blank one."""
    value = arguments.get(name)
    if not isinstance(value, str) or not value.strip():
        raise HarborValidationError(f"{name} must be a non-empty string")
    return value.strip()


def optional_text(arguments: Mapping[str, object], name: str) -> str | None:
    """Return the optional argument ``name`` stripped; refuse a blank one."""
    value = arguments.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise HarborValidationError(f"{name} must be a non-empty string when provided")
    return value.strip()


def integer(
    arguments: Mapping[str, object],
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """Return the integer argument ``name`` or ``default``; refuse it out of bounds."""
    value = arguments.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise HarborValidationError(f"{name} must be an integer")
    if not minimum <= value <= maximum:
        raise HarborValidationError(f"{name} must be between {minimum} and {maximum}")
    return value


def number(
    arguments: Mapping[str, object],
    name: str,
    default: float,
    *,
    minimum: float,
    maximum: float,
) -> float:
    """Return the finite number ``name`` or ``default``; refuse it out of bounds."""
    value = arguments.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise HarborValidationError(f"{name} must be a number")
    selected = float(value)
    if not math.isfinite(selected) or not minimum <= selected <= maximum:
        raise HarborValidationError(f"{name} must be between {minimum} and {maximum}")
    return selected


def boolean(arguments: Mapping[str, object], name: str, *, default: bool) -> bool:
    """Return the boolean argument ``name``, or ``default`` when absent."""
    value = arguments.get(name, default)
    if not isinstance(value, bool):
        raise HarborValidationError(f"{name} must be a boolean")
    return value


def mapping(arguments: Mapping[str, object], name: str) -> dict[str, object]:
    """Return a copy of the object argument ``name``; it may not carry a ``tenant_id``."""
    value = arguments.get(name, {})
    if not isinstance(value, Mapping):
        raise HarborValidationError(f"{name} must be an object")
    result = dict(value)
    if "tenant_id" in result:
        raise HarborValidationError("tenant_id must not be duplicated inside filters")
    return result


def string_list(arguments: Mapping[str, object], name: str) -> tuple[str, ...]:
    """Return the strings of array argument ``name`` stripped; refuse duplicates."""
    value = arguments.get(name, [])
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise HarborValidationError(f"{name} must be an array of non-empty strings")
    normalized = tuple(item.strip() for item in value)
    if len(set(normalized)) != len(normalized):
        raise HarborValidationError(f"{name} must not contain duplicates")
    return normalized


def access(arguments: Mapping[str, object], principal_id: str) -> AccessContext:
    """Return the access context a tool call runs under.

    Inside an invocation, it is the invocation's access, and its principal must be
    ``principal_id``, or ``PermissionError`` is raised. The tenant argument is not compared:
    the MCP registry has already set it to the context's tenant. Outside an invocation, a
    context is built from ``tenant_id`` and ``principal_id``.
    """
    context = current_invocation.get()
    if context is not None:
        if context.access.principal_id != principal_id:
            raise PermissionError("reader tool principal does not match authenticated context")
        return context.access
    return AccessContext(
        principal_id=principal_id,
        tenant_id=TenantId(text(arguments, "tenant_id")),
    )


TENANT_PROPERTY: dict[str, object] = {
    "type": "string",
    "minLength": 1,
    "maxLength": MAX_TENANT_ID_LENGTH,
    "description": "Optional. Narrows the call to one tenant your grants reach; defaults to your own.",
}

FAILURE_RESULT_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["ok", "error", "error_code"],
    "properties": {
        "ok": {"const": False},
        "error": {"type": "string"},
        "error_code": {
            "type": "string",
            "enum": [code.value for code in ToolErrorCode],
            "description": (
                "Why the call failed: invalid_request and query_too_broad are the caller's to "
                "fix; not_enabled and no_indexed_content describe the deployment; "
                "not_configured needs an operator; backend_unavailable is worth retrying later."
            ),
        },
    },
    "additionalProperties": False,
}


def success_or_failure_schema(success_schema: dict[str, object]) -> dict[str, object]:
    """Wrap a tool's success-shape schema with the shared ``{"ok": False, "error", "error_code"}`` shape.

    Every retrieval tool's ``call()`` returns one of exactly two shapes: the declared
    success payload, or the uniform failure payload used across the package. Modeling
    both branches keeps the advertised output schema honest about what a caller can
    actually receive, instead of only describing the happy path.
    """
    return {"type": "object", "oneOf": [success_schema, FAILURE_RESULT_SCHEMA]}
