"""The tenant a request names, through ``X-Tenant-Id`` or ``?tenant_id``.

Naming no tenant means the key's own. Whether the caller may act in the named tenant is
the key check's decision, never this module's. ``?tenant_id`` is read from the request,
not declared as a parameter: a second query parameter would stop FastAPI from expanding a
route's query model into its fields. ``openapi.py`` documents it on every ``/v1``
operation instead, with ``tenant_query_parameter``.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Header, Request

from harborrag_app.operations.schemas.common import TENANT_QUERY_PARAMETER
from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.schemas.ids import TenantId

MAX_TENANT_ID_LENGTH = 128
_TENANT_QUERY_DESCRIPTION = "Tenant to act in, as X-Tenant-Id; both must agree when both are sent"

TenantHeader = Annotated[
    str | None,
    Header(
        alias="X-Tenant-Id",
        description="Tenant to act in; the key's own tenant when absent",
        max_length=MAX_TENANT_ID_LENGTH,
    ),
]


def requested_tenant(request: Request, x_tenant_id: TenantHeader = None) -> TenantId | None:
    """Return the tenant the request names, or ``None`` when it names none.

    An empty value names nothing. A repeated ``tenant_id`` counts with its last value,
    as FastAPI reads a declared parameter.

    Args:
        request: The request, whose ``tenant_id`` query parameter is read.
        x_tenant_id: The ``X-Tenant-Id`` header.

    Returns:
        The named tenant, unchecked.

    Raises:
        HarborValidationError: ``tenant_id`` is over 128 characters, or the header and the
            query parameter name different tenants.
    """
    header = x_tenant_id or None
    query = request.query_params.get(TENANT_QUERY_PARAMETER) or None
    if query is not None and len(query) > MAX_TENANT_ID_LENGTH:
        raise HarborValidationError(
            f"tenant_id is longer than {MAX_TENANT_ID_LENGTH} characters",
            {"field": TENANT_QUERY_PARAMETER},
        )
    if header is not None and query is not None and header != query:
        raise HarborValidationError(
            "X-Tenant-Id and tenant_id disagree", {"field": TENANT_QUERY_PARAMETER}
        )
    named = header or query
    return None if named is None else TenantId(named)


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
