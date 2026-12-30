"""Top-level router composition for the HTTP application.

Every route under ``/v1`` runs the key check, so a router mounted there needs no guard of
its own. The probes and the API docs sit outside ``/v1`` and need no key.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI

from harborrag_app.api.auth.access import authorize_request
from harborrag_app.api.deadline import enforce_deadline
from harborrag_app.api.probes import router as probes_router
from harborrag_app.api.v1.admin.access_routes import routers as access_admin_routers
from harborrag_app.api.v1.admin.connection_routes import routers as connection_admin_routers
from harborrag_app.api.v1.admin.schedule_routes import router as schedules_router
from harborrag_app.api.v1.admin.settings_routes import router as settings_router
from harborrag_app.api.v1.chat.routes import router as chat_router
from harborrag_app.api.v1.evidence.routes import router as evidence_router
from harborrag_app.api.v1.ingestion.failure_routes import router as failures_router
from harborrag_app.api.v1.ingestion.routes import router as ingestion_router
from harborrag_app.api.v1.me import router as me_router
from harborrag_app.api.v1.search.routes import router as search_router

PUBLIC_PREFIX = "/v1"


def register_routes(app: FastAPI) -> None:
    """Mount the probes at the root and the public API under ``/v1``."""
    app.include_router(probes_router)
    public = APIRouter(
        prefix=PUBLIC_PREFIX,
        dependencies=[Depends(enforce_deadline, scope="function"), Depends(authorize_request)],
    )
    for router in (
        me_router,
        search_router,
        evidence_router,
        chat_router,
        *access_admin_routers,
        *connection_admin_routers,
        settings_router,
        ingestion_router,
        failures_router,
        schedules_router,
    ):
        public.include_router(router)
    app.include_router(public)
