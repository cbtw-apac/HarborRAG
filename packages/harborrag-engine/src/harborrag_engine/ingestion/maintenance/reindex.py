"""Connector-free document reindexing service."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from harborrag_core.chunking import ConnectorType
from harborrag_core.contracts.errors import SourceLabelsInvalidError, SourceMappingError
from harborrag_core.domain.document import Document
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion import (
    AdmissionSnapshot,
    BindingKind,
    ChangeFingerprintBuilder,
    DocumentIdentityBuilder,
    DocumentVersionCandidate,
    ProcessingProfile,
    ReindexJob,
    ReindexJobState,
    ReindexProgress,
    SourceAdmissionDecision,
    SourceBinding,
    SourceIdentity,
    identity_for_source,
)
from harborrag_core.ingestion.identity import legacy_identity_for_source
from harborrag_core.ingestion.limits import validate_reindex_limit
from harborrag_core.schemas.ids import DocumentId
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import (
    CanonicalVersionPlanner,
    ChunkVersionRebinder,
    source_version_from_document,
)
from harborrag_engine.ingestion.maintenance.reindex_plan import (
    ReindexPlan,
    processing_profile_from_canonical,
)
from harborrag_engine.ingestion.release.dependencies import DocumentReleaseDependencies
from harborrag_engine.ingestion.release.lifecycle import DocumentVersionLifecycle
from harborrag_engine.ingestion.release.models import (
    DocumentReleaseRequest,
    stored_document_labels,
)
from harborrag_engine.ingestion.release.pipeline import DocumentStagePipeline

from .reindex_reuse import ChunkReuseCoordinator

logger = logging.getLogger("harborrag.engine.ingestion.maintenance.reindex")


@dataclass(frozen=True, slots=True)
class ReindexRequest:
    """Select stale active documents for a connector-free reprojection.

    Attributes:
        reindex_job_id: Identifier of the reindex job; must not be blank.
        tenant_id: Tenant that owns the documents; must not be blank.
        processing: Processing profile the reindexed versions are built under.
        document_id: Reindex only this document when set, otherwise every stale one.
        limit: Maximum documents to reindex in this job.
    """

    reindex_job_id: str
    tenant_id: str
    processing: ProcessingProfile
    document_id: str | None = None
    limit: int = 10_000

    def __post_init__(self) -> None:
        """Reject blank job or tenant IDs and an out-of-range limit."""
        if not self.reindex_job_id.strip() or not self.tenant_id.strip():
            raise ValueError("reindex job and tenant IDs must be non-empty")
        validate_reindex_limit(self.limit)


class DocumentReindexService:
    """Rebuild active versions exclusively from immutable canonical artifacts.

    Args:
        dependencies: Ports and stores the reindex reads and writes.
        pipeline: Stage pipeline that releases each candidate; built from
            ``dependencies`` when omitted.
    """

    def __init__(
        self,
        dependencies: DocumentReleaseDependencies,
        *,
        pipeline: DocumentStagePipeline | None = None,
    ) -> None:
        self._dependencies = dependencies
        self._fingerprints = ChangeFingerprintBuilder()
        self._identities = DocumentIdentityBuilder()
        self._planner = CanonicalVersionPlanner()
        self._chunk_rebinder = ChunkVersionRebinder()
        self._pipeline = pipeline or DocumentStagePipeline(dependencies)
        self._lifecycle = DocumentVersionLifecycle(
            control=dependencies.control,
            canonical_artifacts=dependencies.canonical_artifacts,
            chunk_reader=dependencies.chunk_reader,
            projection_artifacts=dependencies.projection_artifacts,
            failures=dependencies.failures,
        )
        self._reuse = ChunkReuseCoordinator(
            dependencies=dependencies,
            pipeline=self._pipeline,
            lifecycle=self._lifecycle,
            chunk_rebinder=self._chunk_rebinder,
        )

    async def run(self, request: ReindexRequest) -> ReindexJob:
        """Reindex the stale active documents of a tenant without calling a connector.

        A failing document is logged and counted; the others still run. A document whose
        row holds no labels fails and keeps its active version.

        Args:
            request: The job, its tenant, the target processing profile and its scope.

        Returns:
            The finished reindex job with its progress counts.
        """
        target_fingerprint = self._fingerprints.processing_fingerprint(profile=request.processing)
        submitted = await self._dependencies.control.reindex.submit(
            reindex_job_id=request.reindex_job_id,
            document_id=request.document_id,
            target_processing_fingerprint=target_fingerprint,
        )
        if submitted.status == ReindexJobState.COMPLETED:
            return submitted
        await self._dependencies.control.reindex.start(request.reindex_job_id)
        document_ids = await self._dependencies.control.reindex.stale_active_document_ids(
            tenant_id=request.tenant_id,
            target_processing_fingerprint=target_fingerprint,
            document_id=request.document_id,
            limit=request.limit,
        )
        published = 0
        skipped = 0
        failures = 0
        last_error_code: str | None = None
        for document_id in document_ids:
            try:
                was_published = await self._reindex_document(
                    document_id,
                    request=request,
                    target_processing_fingerprint=target_fingerprint,
                )
                if was_published:
                    published += 1
                else:
                    skipped += 1
            except Exception as error:
                logger.exception(
                    "Connector-free document reindex failed",
                    extra={
                        "reindex_job_id": request.reindex_job_id,
                        "document_id": document_id,
                    },
                )
                failures += 1
                last_error_code = _reindex_error_code(error)
        return await self._dependencies.control.reindex.finish(
            request.reindex_job_id,
            progress=ReindexProgress(
                scanned_count=len(document_ids),
                processed_count=len(document_ids),
                published_count=published,
                skipped_count=skipped,
                failure_count=failures,
            ),
            last_error_code=last_error_code,
        )

    async def _reindex_document(
        self,
        document_id: str,
        *,
        request: ReindexRequest,
        target_processing_fingerprint: str,
    ) -> bool:
        active = await self._dependencies.control.document_versions.active_snapshot(document_id)
        if active is None:
            return False
        if active.fingerprints.processing_fingerprint == target_processing_fingerprint:
            return False
        if active.canonical_artifact is None:
            raise ValueError("active document version has no canonical artifact")
        context = StorageOperationContext.system(request.tenant_id)
        canonical = await self._dependencies.canonical_artifacts.get(
            active.canonical_artifact,
            context=context,
        )
        source_identity = source_identity_from_canonical(canonical)
        if str(identity_for_source(source_identity)) != document_id:
            if str(legacy_identity_for_source(source_identity)) == document_id:
                logger.info(
                    "Reindex skipped a document stored under its legacy ID; "
                    "its next scan replaces it document_id=%s",
                    document_id,
                )
                return False
            raise ValueError("canonical source identity does not match document")
        labels = await stored_document_labels(
            self._dependencies.control.document_versions, document_id
        )
        current_processing = processing_profile_from_canonical(
            canonical.provenance.extra.get("processing_profile")
        )
        reindex_plan = ReindexPlan.between(current_processing, request.processing)
        fingerprints = active.fingerprints.model_copy(
            update={"processing_fingerprint": target_processing_fingerprint}
        )
        typed_document_id = DocumentId(document_id)
        document_version_id = self._identities.document_version_id(
            document_id=typed_document_id,
            canonical_content_hash=fingerprints.canonical_content_hash,
            retrieval_metadata_hash=fingerprints.retrieval_metadata_hash,
            processing_fingerprint=target_processing_fingerprint,
        )
        reidentified = self._planner.reidentify(
            canonical,
            document_id=typed_document_id,
            document_version_id=document_version_id,
            source_identity=source_identity,
            processing=request.processing,
        )
        candidate = DocumentVersionCandidate(
            document_id=typed_document_id,
            document_version_id=document_version_id,
            source_identity=source_identity,
            fingerprints=fingerprints,
            labels=labels,
        )
        prepared = await self._pipeline.preparation.prepare_canonical(
            tenant_id=request.tenant_id,
            candidate=candidate,
            document=reidentified,
            decision=SourceAdmissionDecision.FORCE_REPROCESS,
        )
        await self._reuse.preserve_raw_boundary(prepared, active)
        release_request = DocumentReleaseRequest(
            tenant_id=request.tenant_id,
            connector_name=source_identity.connection_id,
            source=SourceRecord(
                id=source_identity.source_item_id,
                source_type=canonical.content_type,
                locator=canonical.provenance.source,
            ),
            source_identity=source_identity,
            admission=AdmissionSnapshot(source_version=source_version_from_document(canonical)),
            processing=request.processing,
            force_reprocess=True,
            labels=labels,
        )
        if not reindex_plan.rebuild_chunks:
            await self._reuse.reuse_chunks_and_representations(
                request=release_request,
                prepared=prepared,
                active=active,
                plan=reindex_plan,
            )
        outcome = await self._pipeline.release_prepared(
            release_request,
            prepared,
        )
        return bool(outcome.published)


def _reindex_error_code(error: Exception) -> str:
    """Return a label error's own code, else ``reindex-<error class>``."""
    if isinstance(error, SourceLabelsInvalidError | SourceMappingError):
        return error.error_code
    return f"reindex-{type(error).__name__.lower()}"


def source_identity_from_canonical(document: Document) -> SourceIdentity:
    """Recover stable source identity without consulting a source connector."""
    metadata = document.provenance.extra
    required = {
        name: str(metadata.get(name, ""))
        for name in (
            "tenant_id",
            "connector_type",
            "connection_id",
            "source_item_id",
            "source_scope_id",
        )
    }
    missing = tuple(name for name, value in required.items() if not value.strip())
    if missing:
        raise ValueError("canonical source identity is incomplete: " + ", ".join(missing))
    binding_kind = BindingKind(str(metadata.get("binding_kind", BindingKind.ROOT.value)))
    parent = metadata.get("parent_source_item_id")
    parent_source_item_id = str(parent) if parent is not None and str(parent).strip() else None
    return SourceIdentity(
        tenant_id=required["tenant_id"],
        connector_type=ConnectorType(required["connector_type"]),
        connection_id=required["connection_id"],
        source_item_id=required["source_item_id"],
        source_scope_id=required["source_scope_id"],
        binding=SourceBinding(
            kind=binding_kind,
            parent_source_item_id=parent_source_item_id,
        ),
    )
