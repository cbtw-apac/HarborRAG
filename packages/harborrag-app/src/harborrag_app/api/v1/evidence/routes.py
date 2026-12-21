"""``GET /v1/evidence/{evidence_id}``: one passage the presented key may read, by its ID.

The route holds no permission logic. The key check runs before it, and the read goes
through the access final check, so a passage outside the key's grants answers exactly as an
unknown ID. No response is cached.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Path, Response
from pydantic import AfterValidator

from harborrag_app.api.dependencies import OperationsDependency, ScopeDependency
from harborrag_app.api.errors import documented_error_responses
from harborrag_app.operations.contract import route_kwargs
from harborrag_app.operations.schemas.evidence import EvidenceOut

router = APIRouter(tags=["Search"])


def _not_blank(evidence_id: str) -> str:
    """Return ``evidence_id`` unchanged, or refuse one that ``str.strip`` empties.

    The evidence selector refuses such an ID too, but only after the route, as a 500. The
    path pattern asks for one non-whitespace character, which the separators U+001C to
    U+001F pass, yet ``strip`` removes them.

    Args:
        evidence_id: The ID from the path.

    Returns:
        ``evidence_id`` itself.

    Raises:
        ValueError: ``evidence_id`` holds only characters ``str.strip`` removes.
    """
    if not evidence_id.strip():
        raise ValueError("evidence ID must not be blank")
    return evidence_id


EvidencePath = Annotated[
    str,
    Path(
        min_length=1,
        max_length=256,
        pattern=r"\S",
        description="A search hit's evidence_id",
    ),
    AfterValidator(_not_blank),
]

RESPONSES: dict[int | str, dict[str, Any]] = {
    **documented_error_responses(
        {
            400: "The key reaches every tenant and the request names none (tenant_required)",
            404: "The passage is unknown or outside the key's grants, with one answer for "
            "both (not_found)",
            422: "The ID is blank or longer than 256 characters (validation_error)",
            503: "Permissions unreadable or a store down (dependency_unavailable)",
            504: "A store was too slow (deadline_exceeded)",
        }
    ),
    200: {
        "description": "The passage, its document version and where it sits",
        "headers": {
            "Cache-Control": {
                "description": "Always no-store: the passage depends on the key's grants",
                "schema": {"type": "string", "const": "no-store"},
            }
        },
    },
}


@router.get(
    "/evidence/{evidence_id}",
    responses=RESPONSES,
    **route_kwargs("read_evidence"),
    summary="Read one passage",
    description="Read one passage the key may read by the evidence_id a search hit gave. "
    "A passage outside the key's grants answers 404, like an unknown ID. The response is "
    "never cached.",
)
async def read_evidence(
    evidence_id: EvidencePath,
    operations: OperationsDependency,
    scope: ScopeDependency,
    response: Response,
) -> EvidenceOut:
    """Return the passage ``evidence_id`` when the key may read it."""
    response.headers["Cache-Control"] = "no-store"
    return await operations.read_evidence(scope, evidence_id)
