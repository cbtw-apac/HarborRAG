"""``POST /v1/search``: the passages the presented key may read, best first.

The route holds no permission logic. The key check runs before it, and the operation
searches as the key. No response is cached.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response

from harborrag_app.api.capacity_dependency import ApiCapacityDependency
from harborrag_app.api.dependencies import OperationsDependency, ScopeDependency
from harborrag_app.api.errors import documented_error_responses
from harborrag_app.operations.contract import route_kwargs
from harborrag_app.operations.schemas.search import SearchRequest, SearchResponse

router = APIRouter(tags=["Search"])

RESPONSES: dict[int | str, dict[str, Any]] = {
    **documented_error_responses(
        {
            400: "The key reaches every tenant and the request names none (tenant_required)",
            403: "Role too low (forbidden), or a filter that needs graph search "
            "(graph_search_closed)",
            404: "A named project or source is missing or outside the key's grants (not_found)",
            409: "Nothing is indexed in the tenant yet (no_indexed_content)",
            422: "A field fails the schema, or a filter cannot be applied or names a "
            "connection (validation_error)",
            429: "Too many searches, or too many at once (rate_limited)",
            503: "Permissions unreadable, or a search store or the embedding model down "
            "(dependency_unavailable)",
            504: "The search passed the server's deadline (deadline_exceeded)",
        }
    ),
    200: {
        "description": "The passages the key may read, best first",
        "headers": {
            "Cache-Control": {
                "description": "Always no-store: the passages depend on the key's grants",
                "schema": {"type": "string", "const": "no-store"},
            }
        },
    },
}


@router.post(
    "/search",
    responses=RESPONSES,
    **route_kwargs("search"),
    summary="Search passages",
    description="Search the passages the key may read, best first. project_ids and "
    "source_ids narrow the search and answer 404 for anything outside the key's grants. "
    "filters only narrow further. The response is never cached.",
)
async def search(
    body: SearchRequest,
    operations: OperationsDependency,
    scope: ScopeDependency,
    _capacity: ApiCapacityDependency,
    response: Response,
) -> SearchResponse:
    """Return the passages the key may read that answer the query."""
    response.headers["Cache-Control"] = "no-store"
    return await operations.search(scope, body)
