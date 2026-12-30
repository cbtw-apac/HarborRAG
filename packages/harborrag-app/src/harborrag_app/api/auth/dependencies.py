"""The credential a request presents and the service that checks it.

A HarborRAG API key in ``Authorization: Bearer`` is the only credential. Every rejected
credential gets the same ``401 unauthenticated`` message, whatever failed. The order of the
checks is set by ``auth.access.authorize_request``.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.security import HTTPBearer

from harborrag_app.operations.scope import UNAUTHENTICATED as UNAUTHENTICATED
from harborrag_engine.security.access_service import AccessService

bearer_scheme = HTTPBearer(auto_error=False)


def get_access_service(request: Request) -> AccessService:
    """Return the access service the lifespan opened for this process."""
    service: AccessService = request.app.state.access_service
    return service
