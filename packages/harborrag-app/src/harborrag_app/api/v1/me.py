"""``GET /v1/me``: what the server read from the caller's key."""

from __future__ import annotations

from fastapi import APIRouter

from harborrag_app.api.auth.access import AuthorizedDependency
from harborrag_app.operations.contract import route_kwargs
from harborrag_core.contracts.access import CallerSummary

router = APIRouter(tags=["Identity"])


@router.get("/me", summary="Who am I", **route_kwargs("me"))
async def me(authorized: AuthorizedDependency) -> CallerSummary:
    """Describe the key's caller, groups, grants and highest role, as IDs only."""
    return CallerSummary.from_access(authorized.access)
