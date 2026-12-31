"""Temporal activities for the failure retry workflow."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from temporalio import activity

from harborrag_core.contracts.errors import MappingGap, SourceMappingError
from harborrag_core.ingestion import DocumentIngestionOutcome
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion.source.models import PlannedDocumentRelease, SourceDispatchSummary
from harborrag_engine.ingestion.source.tasks import source_scan_id
from harborrag_runtime.ingestion.composition import IngestionRuntime
from harborrag_runtime.ingestion.connections import require_fingerprint

from .activity_observability import ActivityObservability
from .conversion import to_workflow_artifact
from .heartbeats import heartbeat_while
from .plan_resolver import PlanDocumentResolver
from .processing_gate import require_processing_for_activity
from .schemas import (
    RetryDocumentFailureInput,
    RetryDocumentInput,
    RetryFailuresInput,
    RetryFinalizationInput,
    RetryPreparationResult,
    RetryTaskFailureInput,
)
from .source_activities import require_label_resolver


class RetryActivitiesMixin:
    """Temporal boundaries for failed-document retry workflows."""

    _runtime: IngestionRuntime
    _observability: ActivityObservability
    _documents: PlanDocumentResolver

    @activity.defn(name="harborrag.prepare_retry_failures")
    async def prepare_retry_failures(
        self,
        request: RetryFailuresInput,
    ) -> RetryPreparationResult:
        """Select the failures to retry and store their plan.

        Each connection is checked once against its current labels. An entry planned with
        other labels is refused, and one planned before labels existed gets the current ones.

        Args:
            request: The retry run, the run it retries and the documents to retry.

        Returns:
            The retry plan and how many documents it holds.

        Raises:
            ApplicationError: Non-retryable, with type ``source_mapping_invalid``, when a
                connection maps to no labels now or to other labels than an entry was planned
                with. Nothing is planned.
        """
        with self._observability.boundary("PrepareRetryFailures"):
            context = StorageOperationContext.system(request.tenant_id)
            original = await self._runtime.source_plans.find(
                task_id=request.original_task_id,
                scan_id=source_scan_id(request.original_task_id),
                context=context,
            )
            if original is None:
                raise ValueError("original ingestion source plan is unavailable")
            planned = await self._runtime.source_plans.documents(original, context=context)
            selected_ids = set(request.document_ids)
            selected = tuple(
                [
                    item
                    async for page in planned.pages()
                    for item in page
                    if item.document_id in selected_ids
                ]
            )
            if len(selected) != len(selected_ids):
                raise ValueError("retry request contains a document outside the source plan")
            selected = await self._labelled(selected, tenant_id=request.tenant_id)
            reference = await self._runtime.source_plans.put_pages_and_index(
                task_id=request.retry_task_id,
                scan_id=source_scan_id(request.retry_task_id),
                planned=selected,
                context=context,
            )
            await self._runtime.sources.begin_retry(
                request.retry_task_id,
                selected=len(selected),
            )
            return RetryPreparationResult(
                plan_reference=to_workflow_artifact(reference),
                document_count=len(selected),
            )

    async def _labelled(
        self, selected: Sequence[PlannedDocumentRelease], *, tenant_id: str
    ) -> tuple[PlannedDocumentRelease, ...]:
        """Check each entry against its connection's current labels, looking each up once.

        Args:
            selected: The entries to retry.
            tenant_id: Tenant that owns the connections.

        Returns:
            The entries, those planned without labels now carrying the current ones.

        Raises:
            SourceMappingError: A connection maps to no labels now, or an entry's labels differ
                from its connection's current ones.
        """
        resolved: dict[str, SourceLabels] = {}
        labelled: list[PlannedDocumentRelease] = []
        for item in selected:
            connection_id = item.request.source_identity.connection_id
            if connection_id not in resolved:
                resolved[connection_id] = await require_label_resolver(self._runtime).resolve(
                    tenant_id=tenant_id, source_key=connection_id
                )
            current = resolved[connection_id]
            if item.request.labels is None:
                labelled.append(replace(item, request=replace(item.request, labels=current)))
            elif item.request.labels != current:
                raise SourceMappingError(MappingGap.CHANGED_SINCE_SUBMISSION)
            else:
                labelled.append(item)
        return tuple(labelled)

    @activity.defn(name="harborrag.retry_document_release")
    async def retry_document_release(
        self,
        request: RetryDocumentInput,
    ) -> DocumentIngestionOutcome:
        """Release one document of a retry, heartbeating so a cancel reaches it.

        The heartbeat starts before the plan lookup, so a stalled store fails with its own
        timeout error instead of a heartbeat timeout.
        """
        with self._observability.boundary("RetryDocumentRelease"):
            return await heartbeat_while(self._retry_one(request), detail="retry-document-release")

    async def _retry_one(self, request: RetryDocumentInput) -> DocumentIngestionOutcome:
        """Resolve the planned release, then release it again."""
        planned = await self._documents.get(request)
        require_processing_for_activity(
            self._runtime.sources, planned.request.processing, planned.request.run_settings
        )
        return await self._runtime.sources.retry_one(
            retry_task_id=request.retry_task_id,
            original_task_id=request.original_task_id,
            planned=planned,
            connector_factory=lambda: self._runtime.connector(
                tenant_id=request.tenant_id,
                task_id=request.retry_task_id,
                configuration_fingerprint=require_fingerprint(
                    planned.request.configuration_fingerprint
                ),
                run_settings=planned.request.run_settings,
            ),
        )

    @activity.defn(name="harborrag.record_retry_document_failure")
    async def record_retry_document_failure(
        self,
        request: RetryDocumentFailureInput,
    ) -> None:
        """Record a document that failed during a retry."""
        with self._observability.boundary("RecordRetryDocumentFailure"):
            planned = await self._documents.get(request.document)
            await self._runtime.sources.record_retry_failure(
                retry_task_id=request.document.retry_task_id,
                original_task_id=request.document.original_task_id,
                planned=planned,
                error_type=request.error_type,
                skip_reason=request.skip_reason,
            )

    @activity.defn(name="harborrag.record_retry_failures_task_failure")
    async def record_retry_failures_task_failure(
        self,
        request: RetryTaskFailureInput,
    ) -> None:
        """Record that the retry task as a whole failed."""
        with self._observability.boundary("RecordRetryFailuresTaskFailure"):
            await self._runtime.sources.fail_retry(
                request.retry_task_id,
                error_code=request.error_code,
            )

    @activity.defn(name="harborrag.finalize_retry_failures")
    async def finalize_retry_failures(self, request: RetryFinalizationInput) -> None:
        """Close the retry task with its summary."""
        with self._observability.boundary("FinalizeRetryFailures"):
            await self._runtime.sources.finish_retry(
                request.retry_task_id,
                selected=request.selected,
                summary=SourceDispatchSummary(
                    published=request.summary.published,
                    unchanged=request.summary.unchanged,
                    failed=request.summary.failed,
                ),
            )
