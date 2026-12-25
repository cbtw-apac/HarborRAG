"""``POST /v1/chat/completions``: one cited answer, in a session or as a one-off question.

The tenant comes from the key (and ``X-Tenant-Id``), the session's owner from the
key's user. A retry with the same ``Idempotency-Key`` and body replays the stored answer
byte for byte.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Header, Request, Response
from fastapi.responses import StreamingResponse

from harborrag_app.api.auth.access import StreamRecheckDependency
from harborrag_app.api.capacity_dependency import ApiCapacityDependency
from harborrag_app.api.dependencies import OperationsDependency, ScopeDependency
from harborrag_app.api.errors import documented_error_responses
from harborrag_app.api.middleware import current_trace_id
from harborrag_app.api.sse import rechecked_frames
from harborrag_app.operations.contract import route_kwargs
from harborrag_app.operations.schemas.chat import ChatCompletionRequest

from .sessions import router as session_router

router = APIRouter(prefix="/chat", tags=["Chat"])

ERROR_RESPONSES = documented_error_responses(
    {
        403: "Role too low (forbidden), or a filter that needs graph search, which is "
        "closed (graph_search_closed)",
        404: "The session is not the caller's, or a project or connection is unknown or "
        "outside the key's grants (not_found)",
        409: "Another answer is being written in the session or with this Idempotency-Key "
        "(session_busy), nothing is indexed in the scope (no_indexed_content), or the "
        "request with this Idempotency-Key failed (invalid_state)",
        422: "A field fails the schema (validation_error), mode advanced or auto "
        "(mode_unavailable), a connection outside the scope's projects "
        "(connection_out_of_scope), or an Idempotency-Key used with another body or other "
        "grants, or whose answer cites a document the key can no longer read (validation_error)",
        503: "No chat model answered (llm_unavailable), or a store is unavailable",
    }
)
COMPLETION_RESPONSES: dict[int | str, dict[str, object]] = {
    200: {
        "content": {
            "text/event-stream": {
                "schema": {
                    "type": "string",
                    "description": "response.started, one response.output_text.delta with the "
                    "answer, then response.completed with the JSON completion body; one error "
                    "event instead when the key no longer passes its check",
                }
            }
        }
    },
}


@router.post(
    "/completions",
    responses=ERROR_RESPONSES | COMPLETION_RESPONSES,
    **route_kwargs("create_chat_completion"),
    summary="Ask a question",
    description="Answer in mode instant or classic, inside a session or as a one-off question "
    "(leave out session_id). The same Idempotency-Key and body within 24 h returns the "
    "stored answer without a second model call.",
)
async def create_chat_completion(  # noqa: PLR0913 - the route's dependencies
    request: Annotated[
        ChatCompletionRequest,
        Body(
            openapi_examples={
                "question": {
                    "summary": "Ask a one-off question",
                    "description": "Answered from everything the key's grants cover in the "
                    "tenant, and not stored.",
                    "value": {"message": "What changed in the release policy?", "stream": False},
                },
                "session_question": {
                    "summary": "Ask in a session",
                    "description": "Use a session_id from POST /v1/chat/sessions.",
                    "value": {
                        "session_id": "ses_0b9c1f2e3d4a5b6c7d8e9f0a1b2c3d4e",
                        "message": "Which runbooks describe the Kubernetes rollback procedure?",
                        "mode": "classic",
                        "stream": False,
                    },
                },
            }
        ),
    ],
    http: Request,
    operations: OperationsDependency,
    scope: ScopeDependency,
    recheck: StreamRecheckDependency,
    _capacity: ApiCapacityDependency,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            min_length=1,
            max_length=128,
            pattern=r".*\S.*",
            description="A retry with the same key and body within 24 h returns the stored result",
        ),
    ] = None,
) -> Response:
    """Answer one question with numbered citations."""
    completion = await operations.create_chat_completion(
        scope, request, idempotency_key=idempotency_key, trace_id=current_trace_id(http)
    )
    replayed = str(completion.replayed).lower()
    if completion.events is not None:
        return StreamingResponse(
            rechecked_frames(completion.events, recheck=recheck),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Idempotency-Replayed": replayed,
            },
        )
    assert completion.body is not None
    return Response(
        content=completion.body.model_dump_json(),
        media_type="application/json",
        headers={"Cache-Control": "no-store", "Idempotency-Replayed": replayed},
    )


router.include_router(session_router)
