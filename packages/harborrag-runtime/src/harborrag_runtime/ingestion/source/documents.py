"""Source-level document release and result recording.

A document's title goes into its stored task result and is returned by the admin API
alongside its document_ref; logs carry its IDs, stage and codes.
"""

from __future__ import annotations

import logging
from pathlib import PurePosixPath

from harborrag_adapters.connectors.base import BaseConnector
from harborrag_adapters.connectors.harbor_connector import HarborConnector
from harborrag_adapters.connectors.registry import connector_registry
from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_core.ingestion import (
    BindingKind,
    DocumentIngestionOutcome,
    SourceAdmissionDecision,
    TaskDocumentResult,
    is_retryable_failure_code,
)
from harborrag_core.observability.log_events import FailureKind, log_event, log_failure
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId
from harborrag_engine.ingestion.release.models import DocumentReleaseOutcome
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_engine.ingestion.source.models import PlannedDocumentRelease

from ..failure_classification import ingestion_failure_classifier

logger = logging.getLogger("harborrag.runtime.ingestion.source_documents")

_NO_INDEXABLE_CONTENT = "no_indexable_content"
_SKIPPED_STATUS = "skipped"


class SourceDocumentService:
    """Release one document and persist its bounded public task outcome.

    Args:
        control: Control-plane database that stores the task's document results.
        documents: Release service that ingests one document.
    """

    def __init__(
        self,
        *,
        control: IngestionControlPlaneDatabase,
        documents: DocumentReleaseService,
    ) -> None:
        self._control = control
        self._documents = documents

    async def release_one(
        self,
        task_id: str,
        planned: PlannedDocumentRelease,
        connector: BaseConnector | HarborConnector,
    ) -> DocumentIngestionOutcome:
        """Release one planned document and record its outcome.

        A release failure is classified, recorded as the document's failed result and
        returned as ``FAILED`` rather than raised.
        """
        try:
            return await self.publish_one(task_id, planned, connector)
        except Exception as error:
            stage = getattr(error, "harborrag_stage", None)
            if not isinstance(stage, str) or not stage:
                stage = "FetchAndCaptureRaw"
            code = ingestion_failure_classifier().classify(stage, error).code
            log_failure(
                logger,
                "ingestion.document_release_failed",
                error,
                FailureKind.EXPECTED,
                task_id=task_id,
                document_id=planned.document_id,
                stage=stage,
                error_code=code,
            )
            await self.record_failed_document(
                task_id,
                planned,
                error_type=code,
                failed_stage=stage,
                skip_reason=getattr(error, "skip_reason", None),
            )
            return DocumentIngestionOutcome.FAILED

    async def publish_one(
        self,
        task_id: str,
        planned: PlannedDocumentRelease,
        connector: BaseConnector | HarborConnector,
    ) -> DocumentIngestionOutcome:
        """Publish one planned document and record its outcome."""
        outcome = await self._documents.release(planned.request, connector)
        return await self.record_published_document(task_id, planned, outcome)

    async def record_published_document(
        self,
        task_id: str,
        planned: PlannedDocumentRelease,
        outcome: DocumentReleaseOutcome,
    ) -> DocumentIngestionOutcome:
        """Record the outcome of a document that was released.

        A document whose active version was retired because it no longer yields
        evidence is stored as skipped, with a skip reason. It still returns
        UNCHANGED, which is how the run's dispatch summary counts it.
        """
        status = (
            DocumentIngestionOutcome.PUBLISHED
            if outcome.published
            else DocumentIngestionOutcome.UNCHANGED
        )
        retired = outcome.decision == SourceAdmissionDecision.REMOVED_CANDIDATE
        stored_status = _SKIPPED_STATUS if retired else status.value
        await self._control.tasks.record_document_result(
            TaskDocumentResult(
                task_id=task_id,
                document_id=DocumentId(planned.document_id),
                document_version_id=(
                    DocumentVersionId(outcome.document_version_id)
                    if outcome.document_version_id is not None
                    else None
                ),
                status=stored_status,
                result={
                    **self._document_summary(planned),
                    "decision": outcome.decision.value,
                    "evidence_chunks": outcome.evidence_chunks,
                    "graph_nodes": outcome.graph_nodes,
                    "graph_relations": outcome.graph_relations,
                    **({"skip_reason": _NO_INDEXABLE_CONTENT} if retired else {}),
                },
            )
        )
        log_event(
            logger,
            "ingestion.document_completed",
            task_id=task_id,
            document_id=planned.document_id,
            status=stored_status,
            decision_kind=outcome.decision.value,
        )
        return status

    async def record_failed_document(
        self,
        task_id: str,
        planned: PlannedDocumentRelease,
        *,
        error_type: str,
        failed_stage: str = "FetchAndCaptureRaw",
        skip_reason: str | None = None,
    ) -> None:
        """Record a document whose release failed."""
        normalized = error_type.strip().lower()
        if not normalized:
            raise ValueError("document failure error type must be non-empty")
        safe_error_code = f"document_release_{normalized}"
        await self._control.tasks.record_document_result(
            TaskDocumentResult(
                task_id=task_id,
                document_id=DocumentId(planned.document_id),
                status="failed",
                result={
                    **self._document_summary(planned),
                    "safe_error_code": safe_error_code,
                    "failure_stage": failed_stage,
                    "retryable": is_retryable_failure_code(safe_error_code),
                    **({"skip_reason": skip_reason} if skip_reason else {}),
                },
            )
        )
        log_event(
            logger,
            "ingestion.document_failed",
            level=logging.WARNING,
            task_id=task_id,
            document_id=planned.document_id,
            stage=failed_stage,
            error_code=safe_error_code,
        )

    @staticmethod
    def _document_summary(planned: PlannedDocumentRelease) -> dict[str, object]:
        identity = planned.request.source_identity
        source = planned.request.source
        if identity.binding.kind == BindingKind.ATTACHMENT:
            document_kind = "attachment"
        else:
            document_kind = connector_registry.get_definition(
                identity.connector_type.value
            ).document_kind
        title = next(
            (
                stripped
                for candidate in (
                    source.metadata.get("title"),
                    source.metadata.get("filename"),
                    source.metadata.get("name"),
                    PurePosixPath(str(source.metadata.get("path") or "")).name,
                )
                if candidate and (stripped := str(candidate).strip())
            ),
            None,
        )
        return {
            "source_item_id": identity.source_item_id,
            "document_kind": document_kind,
            "title": title,
        }
