"""Ingestion behavior shared by application-service test doubles."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from harborrag_core.contracts.errors import (
    IngestionActionStateError,
    IngestionAlreadyCompletedError,
    IngestionNotFoundError,
)
from harborrag_core.contracts.events import HarborEvent
from harborrag_engine.ingestion.models import IngestionCreateCommand
from harborrag_runtime.application.ingestion.follower import IngestionFollower
from harborrag_runtime.application.ingestion.starter import IngestionStarter
from harborrag_runtime.application.schemas import AppResponse


class FixtureIngestionOperations:
    """Run reads of the tenant ``DEFAULT``, which owns every run the doubles know."""

    async def list(self, *, tenant_id: str, **_filters: object) -> dict[str, Any]:
        return {
            "items": [await self.get(tenant_id=tenant_id, ingestion_id="ing_1")],
            "next_cursor": None,
        }

    async def get(self, *, tenant_id: str, ingestion_id: str) -> dict[str, Any]:
        if tenant_id != "DEFAULT":
            raise IngestionNotFoundError(f"ingestion {ingestion_id!r} not found")
        return {
            "ingestion_id": ingestion_id,
            "tenant_id": tenant_id,
            "project_id": "proj-1",
            "connection_id": "smoke-local",
            "mode": "incremental",
            "status": "running",
            "counters": {"discovered": 2, "processed": 1, "skipped": 0, "failed": 0},
            "stages": [],
            "error_category": None,
            "triggered_by": {"principal_type": "user", "principal_id": "u_alex"},
            "settings_revision": "",
            "connection_revision": None,
            "workflow_id": f"harborrag-source:{ingestion_id}",
            "run_id": ingestion_id,
            "trace_id": "",
            "links": {"temporal": "", "grafana": "", "langfuse": ""},
            "created_at": datetime(2026, 8, 1, 9, 24, tzinfo=UTC),
            "finished_at": None,
        }

    async def documents(
        self, *, tenant_id: str, ingestion_id: str, **_page: object
    ) -> dict[str, Any]:
        await self.get(tenant_id=tenant_id, ingestion_id=ingestion_id)
        return {
            "items": [
                {
                    "document_ref": "adr/0001.md",
                    "document_id": "document:1",
                    "status": "succeeded",
                    "stage": "publish",
                    "error_category": None,
                    "duration_ms": None,
                }
            ],
            "next_cursor": None,
        }

    async def act(self, *, tenant_id: str, ingestion_id: str, **_action: object) -> dict[str, Any]:
        if ingestion_id == "complete":
            raise IngestionActionStateError("the ingestion is already complete")
        return await self.get(tenant_id=tenant_id, ingestion_id=ingestion_id)

    async def retry_failures(
        self, *, tenant_id: str, ingestion_id: str, **_retry: object
    ) -> dict[str, Any]:
        await self.get(tenant_id=tenant_id, ingestion_id=ingestion_id)
        return await self.get(tenant_id=tenant_id, ingestion_id=str(uuid4()))


class IngestionServiceFixture:
    """Deterministic public and legacy ingestion service behavior."""

    submissions: list[IngestionCreateCommand]
    idempotency: dict[str, str]
    direct_runs: list[dict[str, object]]
    direct_final_status: str = "completed"
    ingestion_operations: Any = FixtureIngestionOperations()
    connection_service: Any
    project_service: Any
    stream_ingestion_events: Any

    @property
    def ingestion_starter(self) -> IngestionStarter:
        """The real starter over the double's project, connection and run services, once it has them."""
        return IngestionStarter(
            projects=self.project_service,
            connections=self.connection_service,
            runs=self.ingestion_operations,
        )

    @property
    def ingestion_follower(self) -> IngestionFollower:
        """The real follower over the double's run reads and its ``stream_ingestion_events``."""
        return IngestionFollower(runs=self.ingestion_operations, events=self._ingestion_events)

    def _ingestion_events(
        self, task_id: str, *, after_seq: int | None = None
    ) -> AsyncGenerator[HarborEvent, None]:
        """The events of a run from the subclass's ``stream_ingestion_events``, when it has one."""
        return self.stream_ingestion_events(task_id, after_seq=after_seq)  # type: ignore[no-any-return]

    async def run_ingestion(  # noqa: PLR0913 - mirrors the service port
        self,
        *,
        tenant_id: str,
        connector_name: str,
        run_id: str,
        connection_id: str | None = None,
        source_scope_id: str | None = None,
        path: str | None = None,
        pattern: str | None = None,
        recursive: bool = True,
        updated_after: str | None = None,
        max_artifacts: int | None = None,
        include_attachments: bool = True,
        filters: Mapping[str, object] | None = None,
        force_reprocess: bool = False,
    ) -> AppResponse:
        """Every option `ingest run` forwards, so a test can assert the request it made."""
        self.direct_runs.append(
            {
                "tenant_id": tenant_id,
                "connector_name": connector_name,
                "run_id": run_id,
                "connection_id": connection_id,
                "source_scope_id": source_scope_id,
                "path": path,
                "pattern": pattern,
                "recursive": recursive,
                "updated_after": updated_after,
                "max_artifacts": max_artifacts,
                "include_attachments": include_attachments,
                "filters": dict(filters or {}),
                "force_reprocess": force_reprocess,
            }
        )
        return AppResponse(
            True,
            {
                "result": {
                    "task_id": run_id,
                    "status": self.direct_final_status,
                    "discovered": 2,
                    "published": 2,
                    "unchanged": 0,
                    "failed": 0,
                }
            },
        )

    async def submit(
        self,
        command: IngestionCreateCommand,
        *,
        idempotency_key: str | None,
    ) -> dict[str, object]:
        self.submissions.append(command)
        task_id = self.idempotency.get(idempotency_key or "")
        if task_id is None:
            task_id = str(uuid4())
            if idempotency_key is not None:
                self.idempotency[idempotency_key] = task_id
        return {
            "task_id": task_id,
            "status": "PENDING",
            "message": "Ingestion task accepted",
            "submitted_at": datetime(2026, 8, 1, 9, 24, tzinfo=UTC),
        }

    async def get_task(self, task_id: str) -> dict[str, object]:
        return {
            "task_id": task_id,
            "tenant": "DEFAULT",
            "status": "RUNNING",
            "stage": "PROCESSING_DOCUMENTS",
            "source": {"type": "local", "connection_id": "smoke-local"},
            "progress": {
                "discovered": 2,
                "admitted": 2,
                "processed": 1,
                "succeeded": 1,
                "failed": 0,
                "skipped": 0,
                "removed": 0,
            },
            "submitted_at": datetime(2026, 8, 1, 9, 24, tzinfo=UTC),
            "started_at": datetime(2026, 8, 1, 9, 24, 2, tzinfo=UTC),
            "completed_at": None,
            "message": "Processing admitted documents",
        }

    async def pause(self, task_id: str, *, actor: str | None = None) -> dict[str, object]:
        if task_id == "complete":
            raise IngestionAlreadyCompletedError("The ingestion task is already complete.")
        return {
            "task_id": task_id,
            "status": "PENDING",
            "message": "Pause requested",
        }

    async def resume(self, task_id: str, *, actor: str | None = None) -> dict[str, object]:
        if task_id == "complete":
            raise IngestionAlreadyCompletedError("The ingestion task is already complete.")
        return {
            "task_id": task_id,
            "status": "RUNNING",
            "message": "Resume requested",
        }

    async def cancel(self, task_id: str, *, actor: str | None = None) -> dict[str, object]:
        if task_id == "complete":
            raise IngestionAlreadyCompletedError("The ingestion task is already complete.")
        return {
            "task_id": task_id,
            "status": "RUNNING",
            "message": "Cancellation requested",
        }

    async def retry_failures(
        self,
        *,
        task_id: str,
        document_ids: list[str],
    ) -> dict[str, object]:
        return {
            "task_id": task_id,
            "retry_task_id": str(uuid4()),
            "accepted_document_count": len(document_ids) or 1,
            "message": "Failed documents accepted for retry",
        }
