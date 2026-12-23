"""Temporal activities that run the per-document ingestion stages."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace

from temporalio import activity
from temporalio.client import Client
from temporalio.exceptions import ApplicationError

from harborrag_adapters.parsers import ParserUnavailableError
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborValidationError,
    SourceMappingError,
)
from harborrag_core.ingestion import DocumentIngestionOutcome
from harborrag_core.ingestion.run_contracts import SourceSubmission
from harborrag_engine.ingestion.release.models import DocumentReleaseRequest
from harborrag_engine.ingestion.release.stage_models import RawCaptureStageResult
from harborrag_engine.ingestion.source.models import PlannedDocumentRelease
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config.temporal import TemporalRuntimeConfig
from harborrag_runtime.execution.gateway import prepare_configured_source_submission
from harborrag_runtime.ingestion.composition import IngestionRuntime
from harborrag_runtime.ingestion.connections import require_fingerprint
from harborrag_runtime.ingestion.observability import IngestionTelemetry

from .activity_observability import ActivityObservability
from .conversion import (
    to_capture_stage,
    to_prepared_document,
    to_prepared_stage,
    to_raw_capture_result,
)
from .gateway import to_temporal_source
from .heartbeats import heartbeat_while, last_heartbeat_detail
from .plan_resolver import PlanDocumentResolver
from .retry_activities import RetryActivitiesMixin
from .schemas import (
    DocumentFailureInput,
    DocumentIngestionInput,
    PreparedDocument,
    RawCaptureResult,
    ScheduledRunMetricInput,
    ScheduledSourcePreparation,
    ScheduledSourcePreparationInput,
)
from .source_activities import SourceActivitiesMixin


class IngestionActivities(RetryActivitiesMixin, SourceActivitiesMixin):
    """Thin Temporal boundaries around durable ingestion application services.

    Args:
        runtime: Ingestion services, stores and connectors the activities call.
        temporal_client: Client for native workflow pauses; ``None`` skips them.
        telemetry: Ingestion metrics sink; a default one when ``None``.
        settings: Runtime settings that scheduled firings are prepared from.
        temporal_config: The config this worker polls with, so children go to
            queues it serves.
    """

    def __init__(
        self,
        runtime: IngestionRuntime,
        *,
        temporal_client: Client | None = None,
        telemetry: IngestionTelemetry | None = None,
        settings: RuntimeSettings | None = None,
        temporal_config: TemporalRuntimeConfig | None = None,
    ) -> None:
        self._runtime = runtime
        self._settings = settings
        self._temporal_config = temporal_config
        self._temporal_client = temporal_client
        self._observability = ActivityObservability(telemetry or IngestionTelemetry())
        self._documents = PlanDocumentResolver(runtime.source_plans)

    @activity.defn(name="harborrag.prepare_scheduled_source")
    async def prepare_scheduled_source(
        self,
        request: ScheduledSourcePreparationInput,
    ) -> ScheduledSourcePreparation:
        """Prepare a scheduled firing from this worker's current configuration.

        The firing is skipped while the connection has a pending, running or paused
        run, or its scope a running scan. A run keeps dispatching and finalizing for
        hours after its scan ends. The connection's pinned run settings also set the
        run's document activity timeout and attempts.

        Args:
            request: The schedule's tenant, connection and source scope.

        Returns:
            The source workflow input, or no source when the firing is skipped.

        Raises:
            ApplicationError: Non-retryable when the worker lacks settings or a
                connection store, or the connection is removed, being deleted, invalid
                or maps to no project of its tenant, since none of these heal on retry.
                An unmapped connection fails with type ``source_mapping_invalid``.
        """
        settings = self._settings
        temporal_config = self._temporal_config
        if settings is None or temporal_config is None:
            raise ApplicationError(
                "worker was started without runtime settings", non_retryable=True
            )
        resolver = self._runtime.connection_resolver
        if resolver is None:
            raise ApplicationError("worker has no connection store", non_retryable=True)
        try:
            connection = await resolver.resolve(
                tenant_id=request.tenant_id, source_key=request.connection_id
            )
            prepared = prepare_configured_source_submission(
                settings,
                SourceSubmission(
                    task_id=request.task_id,
                    tenant_id=request.tenant_id,
                    connector_name=request.connection_id,
                    connection_id=request.connection_id,
                    source_scope_id=request.source_scope_id,
                    force_reprocess=request.force_reprocess,
                ),
                connection=connection,
                chunking_config=self._runtime.chunking_config,
                chunking_strategies=self._runtime.chunking_strategies,
            )
        except SourceMappingError as error:
            raise ApplicationError(
                "source mapping is invalid", type=error.error_code, non_retryable=True
            ) from error
        except (ValueError, HarborValidationError, HarborConflictError) as error:
            raise ApplicationError(
                str(error), type=type(error).__name__, non_retryable=True
            ) from error
        control = self._runtime.control
        if await control.source_scans.has_running_scan(prepared.source_scope_id) or (
            await control.connection_records.active_task(
                tenant_id=prepared.tenant_id, connection_id=prepared.connection_id
            )
            is not None
        ):
            return ScheduledSourcePreparation(source=None, source_scope_id=prepared.source_scope_id)
        source = replace(
            to_temporal_source(prepared),
            workflow_options=temporal_config.workflow_options().for_run(prepared.run_settings),
        )
        return ScheduledSourcePreparation(source=source, source_scope_id=prepared.source_scope_id)

    @activity.defn(name="harborrag.record_scheduled_run_metrics")
    async def record_scheduled_run_metrics(self, request: ScheduledRunMetricInput) -> None:
        """Record a scheduled run's outcome in telemetry."""
        self._runtime.telemetry.record_scheduled_run(
            request.schedule_id,
            request.outcome,
            schedule_to_start_seconds=request.schedule_to_start_seconds,
        )

    @activity.defn(name="harborrag.fetch_and_capture_raw")
    async def fetch_and_capture_raw(
        self,
        request: DocumentIngestionInput,
    ) -> RawCaptureResult:
        """Fetch the document from its connector and capture the raw bytes.

        The heartbeat starts before the plan lookup, so a stalled store fails with its own
        timeout error instead of a heartbeat timeout.
        """
        with self._observability.boundary("FetchAndCaptureRaw"):
            planned, result = await heartbeat_while(
                self._fetch_and_capture(request), detail="fetch-and-capture"
            )
            self._observability.record_capture(
                result,
                planned.request.source_identity.connector_type.value,
            )
            return to_raw_capture_result(request, result)

    async def _fetch_and_capture(
        self, request: DocumentIngestionInput
    ) -> tuple[PlannedDocumentRelease, RawCaptureStageResult]:
        """Resolve the planned release, build its connector, then fetch and capture it."""
        planned = await self._documents.get(request)
        connector = await self._runtime.connector(
            tenant_id=request.tenant_id,
            task_id=request.task_id,
            configuration_fingerprint=require_fingerprint(
                planned.request.configuration_fingerprint
            ),
            run_settings=planned.request.run_settings,
        )
        result = await self._runtime.stages.preparation.fetch_and_capture(
            planned.request,
            connector,
        )
        return planned, result

    async def _run_stage[StageInputT, ResultT](
        self,
        document: DocumentIngestionInput,
        stage: Callable[[DocumentReleaseRequest, StageInputT], Awaitable[ResultT]],
        stage_input: StageInputT,
        *,
        detail: object,
    ) -> ResultT:
        """Resolve the planned release and run ``stage`` on it under one heartbeat.

        The heartbeat starts before the plan lookup, so a stalled store fails with its own
        timeout error instead of a heartbeat timeout.
        """

        async def lookup_and_run() -> ResultT:
            planned = await self._documents.get(document)
            return await stage(planned.request, stage_input)

        return await heartbeat_while(lookup_and_run(), detail=detail)

    @activity.defn(name="harborrag.parse_and_normalize")
    async def parse_and_normalize(
        self,
        request: RawCaptureResult,
    ) -> PreparedDocument:
        """Parse the raw document and normalize it.

        Parsing runs in-process. The isolated-subprocess attempt that used to precede this could
        never succeed -- the preparation stages hold the parser registry's local closures, the
        database engine and the S3 client, none of which pickle -- so every parse paid for a failed
        spawn attempt and then ran here anyway.
        """
        with self._observability.boundary("ParseAndNormalize"):
            prior = last_heartbeat_detail()
            prior_attempt_count = 0
            if prior is not None:
                prior_attempt_count = 1
                if isinstance(prior, dict):
                    candidate = prior.get("prior_attempt_count")
                    if isinstance(candidate, int) and candidate >= 0:
                        prior_attempt_count = candidate + 1
            heartbeat_detail = {
                "stage": "parse-and-normalize",
                "task_id": request.document.task_id,
                "document_id": request.document_id,
                "document_index": request.document.document_index,
                "mode": "in-process",
                "resumed": prior is not None,
                "prior_attempt_count": prior_attempt_count,
            }
            try:
                prepared_stage = await self._run_stage(
                    request.document,
                    self._runtime.stages.preparation.parse_and_normalize,
                    to_capture_stage(request),
                    detail=heartbeat_detail,
                )
            except ParserUnavailableError as error:
                raise ApplicationError(
                    str(error), type="parser_unavailable", non_retryable=True
                ) from error
            self._observability.record_prepared(prepared_stage)
            return to_prepared_document(request.document, prepared_stage)

    @activity.defn(name="harborrag.sync_content_units")
    async def sync_content_units(
        self,
        request: PreparedDocument,
    ) -> PreparedDocument:
        """Sync the document's content units."""
        with self._observability.boundary("SyncContentUnits"):
            await self._run_stage(
                request.document,
                self._runtime.stages.preparation.sync_content_units,
                to_prepared_stage(request),
                detail="sync-content-units",
            )
            return request

    @activity.defn(name="harborrag.persist_canonical")
    async def persist_canonical(
        self,
        request: PreparedDocument,
    ) -> PreparedDocument:
        """Persist the canonical document."""
        with self._observability.boundary("PersistCanonical"):
            await self._run_stage(
                request.document,
                self._runtime.stages.preparation.persist_canonical,
                to_prepared_stage(request),
                detail="persist-canonical",
            )
            return request

    @activity.defn(name="harborrag.chunk_and_validate")
    async def chunk_and_validate(
        self,
        request: PreparedDocument,
    ) -> PreparedDocument:
        """Chunk the document and validate the chunks."""
        with self._observability.boundary("ChunkAndValidate"):
            statistics = await self._run_stage(
                request.document,
                self._runtime.stages.preparation.chunk_and_validate,
                to_prepared_stage(request),
                detail="chunk-and-validate",
            )
            self._observability.record_chunking(statistics)
            return request

    @activity.defn(name="harborrag.encode_chunks")
    async def encode_chunks(
        self,
        request: PreparedDocument,
    ) -> PreparedDocument:
        """Encode the document's chunks."""
        with self._observability.boundary("EncodeChunks"):
            await self._run_stage(
                request.document,
                self._runtime.stages.preparation.encode_chunks,
                to_prepared_stage(request),
                detail="encode-chunks",
            )
            return request

    @activity.defn(name="harborrag.build_relations")
    async def build_relations(
        self,
        request: PreparedDocument,
    ) -> PreparedDocument:
        """Build the document's relations."""
        with self._observability.boundary("BuildRelations"):
            await self._run_stage(
                request.document,
                self._runtime.stages.projections.build_relations,
                to_prepared_stage(request),
                detail="build-relations",
            )
            return request

    @activity.defn(name="harborrag.build_projections")
    async def build_projections(
        self,
        request: PreparedDocument,
    ) -> PreparedDocument:
        """Build the document's projections."""
        with self._observability.boundary("BuildProjections"):
            await self._run_stage(
                request.document,
                self._runtime.stages.projections.build_projections,
                to_prepared_stage(request),
                detail="build-projections",
            )
            return request

    @activity.defn(name="harborrag.write_vector_projection")
    async def write_vector_projection(
        self,
        request: PreparedDocument,
    ) -> PreparedDocument:
        """Write the document's vector projection."""
        with self._observability.boundary("WriteVectorProjection"):
            await self._run_stage(
                request.document,
                self._runtime.stages.projections.write_vector_projection,
                to_prepared_stage(request),
                detail="write-vector-projection",
            )
            return request

    @activity.defn(name="harborrag.write_graph_projection")
    async def write_graph_projection(
        self,
        request: PreparedDocument,
    ) -> PreparedDocument:
        """Write the document's graph projection."""
        with self._observability.boundary("WriteGraphProjection"):
            await self._run_stage(
                request.document,
                self._runtime.stages.projections.write_graph_projection,
                to_prepared_stage(request),
                detail="write-graph-projection",
            )
            return request

    @activity.defn(name="harborrag.verify_projections")
    async def verify_projections(
        self,
        request: PreparedDocument,
    ) -> PreparedDocument:
        """Verify the document's projections."""
        with self._observability.boundary("VerifyProjections"):
            await self._run_stage(
                request.document,
                self._runtime.stages.projections.verify_projections,
                to_prepared_stage(request),
                detail="verify-projections",
            )
            return request

    @activity.defn(name="harborrag.publish_version")
    async def publish_version(
        self,
        request: PreparedDocument,
    ) -> DocumentIngestionOutcome:
        """Publish the document version once its labels pass the publication gate.

        The gate checks the labels of the request the run's plan holds for the document.
        A label failure is not retried.
        """
        with self._observability.boundary("PublishVersion"):
            planned = await self._documents.get(request.document)
            outcome = await self._runtime.stages.projections.publish_version(
                planned.request,
                to_prepared_stage(request),
            )
            self._observability.record_publication(
                outcome,
                planned.request.source_identity.connector_type.value,
            )
            return await self._runtime.sources.record_published_document(
                request.document.task_id,
                planned,
                outcome,
            )

    @activity.defn(name="harborrag.record_document_failure")
    async def record_document_failure(
        self,
        request: DocumentFailureInput,
    ) -> None:
        """Record the document's failure."""
        with self._observability.boundary("RecordDocumentFailure"):
            planned = await self._documents.get(request.document)
            if request.prepared is not None:
                await self._runtime.stages.preparation.record_failure(
                    to_prepared_stage(request.prepared),
                    stage=request.failed_stage,
                    error=RuntimeError(request.error_type),
                )
            await self._runtime.sources.record_failed_document(
                request.document.task_id,
                planned,
                error_type=request.error_type,
                failed_stage=request.failed_stage,
                skip_reason=request.skip_reason,
            )
            self._observability.record_document_failure(
                planned.request.source_identity.connector_type.value,
            )
