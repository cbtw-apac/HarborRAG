"""Chat sessions: create one, list the caller's own, and read a session's history.

The owner of a session is assembled from the verified key and its tenant, never
from request fields. A caller cannot widen a listing or read another reader's
history by guessing a session ID: both answer as if the session did not exist.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response

from harborrag_app.api.dependencies import OperationsDependency, ScopeDependency
from harborrag_app.api.errors import documented_error_responses
from harborrag_app.operations.contract import route_kwargs
from harborrag_app.operations.schemas.chat import (
    ChatSessionCreateRequest,
    MessageList,
    Session,
    SessionList,
)


def _no_store(response: Response) -> None:
    """Keep conversation content out of shared caches."""
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/sessions", dependencies=[Depends(_no_store)])

CREATE_ERRORS = documented_error_responses(
    {
        404: "project_id is unknown or outside the key's grants (not_found)",
        422: "A field fails the schema (validation_error)",
        503: "The conversation store or the permission store is unavailable",
    }
)
LIST_ERRORS = documented_error_responses(
    {
        422: "A malformed or foreign cursor, or a limit out of range",
        503: "The conversation store is unavailable",
    }
)
READ_ERRORS = documented_error_responses(
    {
        404: "The session does not exist or is not the caller's",
        422: "A malformed or foreign cursor, or a limit out of range",
        503: "The conversation store or the permission store is unavailable",
    }
)

CursorQuery = Annotated[
    str | None,
    Query(min_length=1, max_length=512, description="next_cursor from the previous page"),
]
LimitQuery = Annotated[int, Query(ge=1, le=100, description="Page size")]
SessionPath = Annotated[
    str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
]


@router.post(
    "",
    responses=CREATE_ERRORS,
    name="create_chat_session",
    **route_kwargs("create_chat_session"),
)
async def create_chat_session(
    request: ChatSessionCreateRequest, operations: OperationsDependency, scope: ScopeDependency
) -> Session:
    """Start a session, scoped to one project of the tenant for its whole life."""
    return await operations.create_chat_session(scope, request)


@router.get(
    "",
    responses=LIST_ERRORS,
    name="list_chat_sessions",
    **route_kwargs("list_chat_sessions"),
)
async def list_sessions(
    operations: OperationsDependency,
    scope: ScopeDependency,
    cursor: CursorQuery = None,
    limit: LimitQuery = 20,
    q: Annotated[str | None, Query(max_length=200, description="Search titles")] = None,
) -> SessionList:
    """The caller's sessions, newest activity first."""
    return await operations.list_chat_sessions(scope, cursor=cursor, limit=limit, q=q)


@router.get(
    "/{session_id}/messages",
    responses=READ_ERRORS,
    **route_kwargs("list_conversation_messages"),
)
async def list_conversation_messages(
    session_id: SessionPath,
    operations: OperationsDependency,
    scope: ScopeDependency,
    cursor: CursorQuery = None,
    limit: LimitQuery = 20,
) -> MessageList:
    """A session's messages with their citations, newest first.

    An answer made under other access than the key has in the tenant now, or that cites a
    document the key can no longer read, is redacted.
    """
    return await operations.list_conversation_messages(
        scope, session_id, cursor=cursor, limit=limit
    )
