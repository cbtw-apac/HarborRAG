"""The tenant a request names, through ``X-Tenant-Id`` or ``?tenant_id``.

Naming no tenant means the key's own. Whether the caller may act in the named tenant is
the key check's decision, never this module's. ``?tenant_id`` is read from the request,
not declared as a parameter: a second query parameter would stop FastAPI from expanding a
route's query model into its fields. ``openapi.py`` documents it on every ``/v1``
operation instead, with ``tenant_query_parameter``. Both values are checked here, where
the field that carried the tenant is known, so a refusal can name it: their characters
before their length, then the rest of the tenant ID rule. The header's 128-character limit
is documented but not enforced by FastAPI.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Header, Request
from pydantic import WithJsonSchema

from harborrag_app.operations.schemas.common import TENANT_QUERY_PARAMETER
from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE, has_invisible_character
from harborrag_core.schemas.ids import TenantId
from harborrag_engine.security.access_admin_inputs import check_tenant_id

MAX_TENANT_ID_LENGTH = 128
TENANT_HEADER = "X-Tenant-Id"
_TENANT_QUERY_DESCRIPTION = "Tenant to act in, as X-Tenant-Id; both must agree when both are sent"

_DocumentedTenant = Annotated[
    str, WithJsonSchema({"type": "string", "maxLength": MAX_TENANT_ID_LENGTH})
]
"""A tenant string whose schema shows the limit that ``requested_tenant`` checks."""

TenantHeader = Annotated[
    _DocumentedTenant | None,
    Header(alias=TENANT_HEADER, description="Tenant to act in; the key's own tenant when absent"),
]


def requested_tenant(request: Request, x_tenant_id: TenantHeader = None) -> TenantId | None:
    """Return the tenant the request names, or ``None`` when it names none.

    An empty value names nothing. A repeated ``tenant_id`` counts with its last value,
    as FastAPI reads a declared parameter. An invisible or control character, which
    ``has_invisible_character`` finds, is refused first, with the text MCP uses, then a
    value over 128 characters, then one ``check_tenant_id`` refuses; PostgreSQL would fail a
    NUL's lookup as an outage. The error names the header when both carry the value.

    Args:
        request: The request, whose ``tenant_id`` query parameter is read.
        x_tenant_id: The ``X-Tenant-Id`` header.

    Returns:
        The named tenant, a well-formed ID that may not exist.

    Raises:
        HarborValidationError: The header or the query parameter is not a tenant ID, or
            they name different tenants.
    """
    header = x_tenant_id or None
    query = request.query_params.get(TENANT_QUERY_PARAMETER) or None
    named_by = ((TENANT_HEADER, header), (TENANT_QUERY_PARAMETER, query))
    for field, value in named_by:
        if value is not None and has_invisible_character(value):
            raise HarborValidationError(TENANT_ID_CHARACTER_MESSAGE, {"field": field})
    for field, value in named_by:
        if value is not None and len(value) > MAX_TENANT_ID_LENGTH:
            raise HarborValidationError(
                f"{field} is longer than {MAX_TENANT_ID_LENGTH} characters", {"field": field}
            )
    if header is not None and query is not None and header != query:
        raise HarborValidationError(
            "X-Tenant-Id and tenant_id disagree", {"field": TENANT_QUERY_PARAMETER}
        )
    for field, value in named_by:
        if value is not None:
            check_tenant_id(TenantId(value), field=field)
            return TenantId(value)
    return None


def tenant_query_parameter() -> dict[str, object]:
    """Return the OpenAPI entry of ``?tenant_id``, as FastAPI renders a declared one."""
    return {
        "name": TENANT_QUERY_PARAMETER,
        "in": "query",
        "required": False,
        "schema": {
            "anyOf": [{"type": "string", "maxLength": MAX_TENANT_ID_LENGTH}, {"type": "null"}],
            "description": _TENANT_QUERY_DESCRIPTION,
            "title": "Tenant Id",
        },
        "description": _TENANT_QUERY_DESCRIPTION,
    }
