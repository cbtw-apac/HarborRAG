"""Provider-independent operations consumed by document release services."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from harborrag_core.ingestion import (
    ActiveDocumentVersion,
    ActiveSourceDocument,
    ArtifactReference,
    DocumentFailure,
    DocumentRetirementResult,
    DocumentVersionCandidate,
    DocumentVersionSnapshot,
    DocumentVersionState,
    ProjectionCleanupJob,
    ProjectionManifest,
    PublicationResult,
    ReindexJob,
    ReindexProgress,
)
from harborrag_core.ingestion.labels import SourceLabels


class DocumentVersionPort(Protocol):
    """Durable documents and their versions, moved through guarded states."""

    async def create_candidate(self, candidate: DocumentVersionCandidate) -> DocumentVersionState:
        """Register a candidate version, or return the state of the one already stored.

        The document is stored with the candidate's labels. A document stored without
        labels gains them, and one stored with other labels is left unchanged. A
        candidate without labels changes no labels.

        Args:
            candidate: The version to register, with its document's labels.

        Returns:
            PENDING for a new version, otherwise the stored version's state.

        Raises:
            SourceLabelsInvalidError: The document holds other labels, or the labels
                belong to another tenant (``DOCUMENT_MISMATCH``).
            SourceMappingError: The labels name no source of their project and tenant
                (``SOURCE_MISSING``).
        """
        ...

    async def transition(
        self,
        document_version_id: str,
        target: DocumentVersionState,
        *,
        artifact_column: str | None = None,
        artifact: ArtifactReference | None = None,
    ) -> None:
        """Move a version to ``target``, recording the artifact that stage produced."""
        ...

    async def save_projection_manifest(self, manifest: ProjectionManifest) -> None:
        """Store a version's projection manifest, which never changes once stored."""
        ...

    async def mark_verified(self, document_version_id: str) -> None:
        """Mark a version with a stored manifest verified."""
        ...

    async def refresh_admission_change_key(
        self, document_version_id: str, *, admission_change_key: str
    ) -> None:
        """Store the change key the source now reports on an active version.

        A refetch that found the content unchanged records the new key, so the next
        run decides the item is unchanged before fetching it. A version that is not
        active is left as it is.

        Args:
            document_version_id: The active version.
            admission_change_key: The key the source reported for the item this run.
        """

    async def active_versions(
        self, document_ids: Sequence[str]
    ) -> dict[str, ActiveDocumentVersion]:
        """Return the active version of each document that has one."""
        ...

    async def document_labels(self, document_ids: Sequence[str]) -> dict[str, SourceLabels]:
        """Return the tenant, project and source labels stored on each document.

        Documents that are unknown or carry no project and source are left out. An empty
        ``document_ids`` returns at once, without a round trip.

        Args:
            document_ids: Documents to read, in any tenant.

        Returns:
            The labels of each labelled document, by document ID.
        """
        ...

    async def get_version(self, document_version_id: str) -> DocumentVersionSnapshot | None:
        """Return a version, or ``None`` when it is unknown."""
        ...

    async def prepare_replay(self, document_version_id: str) -> DocumentVersionState:
        """Restore a failed, retired or purged version so it can be built again."""
        ...

    async def resume_failed(self, document_version_id: str) -> DocumentVersionState:
        """Restore a failed version for a replay; any other version keeps its state."""
        ...

    async def active_snapshot(self, document_id: str) -> DocumentVersionSnapshot | None:
        """Return a document's active version, or ``None`` when none is active."""
        ...

    async def resolve_active_sources(
        self,
        *,
        tenant_id: str,
        connector_type: str,
        connection_id: str,
        source_item_ids: Sequence[str],
    ) -> dict[str, ActiveSourceDocument]:
        """Return the active document of each source item across one connection's scopes."""
        ...

    async def resolve_unambiguous_active_sources(
        self, *, tenant_id: str, connector_type: str, source_item_ids: Sequence[str]
    ) -> dict[str, ActiveSourceDocument]:
        """Return the active document of each source item held by exactly one connection."""
        ...

    async def active_relation_document_ids(
        self,
        *,
        tenant_id: str,
        processing_fingerprint: str,
        anchor_document_id: str | None = None,
        limit: int = 100000,
    ) -> tuple[str, ...]:
        """Select one tenant's active documents whose source edges may need repair."""
        ...


class DocumentPublisherPort(Protocol):
    """Switches a document's active version."""

    async def publish(
        self, *, document_id: str, candidate_document_version_id: str
    ) -> PublicationResult:
        """Make a verified candidate the document's active version."""
        ...

    async def retire_removed(self, *, document_id: str) -> DocumentRetirementResult:
        """Retire a document its source removed, keeping its canonical artifacts."""
        ...


class ReindexJobPort(Protocol):
    """Durable reindex jobs and the stale documents they select."""

    async def submit(
        self,
        *,
        reindex_job_id: str,
        target_processing_fingerprint: str,
        document_id: str | None = None,
    ) -> ReindexJob:
        """Register a reindex job, or return the one already stored under its ID."""
        ...

    async def start(self, reindex_job_id: str) -> ReindexJob:
        """Mark a reindex job running."""
        ...

    async def finish(
        self, reindex_job_id: str, *, progress: ReindexProgress, last_error_code: str | None = None
    ) -> ReindexJob:
        """Close a reindex job with its counts and its last failure code."""
        ...

    async def get(self, reindex_job_id: str) -> ReindexJob | None:
        """Return a reindex job, or ``None`` when it is unknown."""
        ...

    async def stale_active_document_ids(
        self,
        *,
        tenant_id: str,
        target_processing_fingerprint: str,
        document_id: str | None = None,
        after_document_id: str | None = None,
        limit: int = 10000,
    ) -> tuple[str, ...]:
        """Return active documents built under another processing profile, in ID order.

        Args:
            tenant_id: Tenant that owns the documents.
            target_processing_fingerprint: Fingerprint an up-to-date version has.
            document_id: Return only this document, when it is stale.
            after_document_id: Return only documents that sort after this ID. Pass the
                last ID of one page to read the next.
            limit: Maximum number of IDs to return.
        """
        ...


class IngestionReliabilityPort(Protocol):
    """Document failures and the cleanup of projections nothing will publish."""

    async def record_failure(self, failure: DocumentFailure) -> None:
        """Record why a document version failed."""
        ...

    async def enqueue_cleanup(
        self, *, document_id: str, document_version_id: str
    ) -> ProjectionCleanupJob:
        """Queue the cleanup of a version's staged projections."""
        ...

    async def pending_cleanup_jobs(
        self,
        *,
        tenant_id: str,
        limit: int = 100,
        document_ids: Sequence[str] | None = None,
        source_scope_id: str | None = None,
    ) -> tuple[ProjectionCleanupJob, ...]:
        """Return a tenant's queued cleanups, optionally of some documents or one scope."""
        ...

    async def cleanup_for_version(self, document_version_id: str) -> ProjectionCleanupJob | None:
        """Return the cleanup of a version, or ``None`` when none was queued."""
        ...

    async def claim_cleanup(self, cleanup_job_id: str) -> ProjectionCleanupJob | None:
        """Claim a cleanup for this worker, or return ``None`` when it is taken.

        The returned job is the claim: the methods below change the cleanup only while it
        is still running for that attempt, and otherwise return ``False``.
        """
        ...

    async def renew_cleanup(self, claim: ProjectionCleanupJob) -> bool:
        """Start the claim's lease again, before each delete the worker makes."""
        ...

    async def complete_cleanup(self, claim: ProjectionCleanupJob) -> bool:
        """Mark a claimed cleanup done."""
        ...

    async def cancel_cleanup(self, claim: ProjectionCleanupJob, *, safe_reason_code: str) -> bool:
        """Cancel a claimed cleanup, recording why."""
        ...

    async def fail_cleanup(self, claim: ProjectionCleanupJob, *, safe_error_code: str) -> bool:
        """Mark a claimed cleanup failed, recording its safe error code."""
        ...

    async def projection_manifest(self, document_version_id: str) -> ProjectionManifest | None:
        """Return a version's projection manifest, or ``None`` when none is stored."""
        ...


class DocumentControlPort(Protocol):
    """The control-plane stores document release reads and writes."""

    @property
    def document_versions(self) -> DocumentVersionPort:
        """Documents and their versions."""
        ...

    @property
    def publisher(self) -> DocumentPublisherPort:
        """Active-version switches."""
        ...

    @property
    def reliability(self) -> IngestionReliabilityPort:
        """Failures and projection cleanups."""
        ...

    @property
    def reindex(self) -> ReindexJobPort:
        """Reindex jobs."""
        ...
