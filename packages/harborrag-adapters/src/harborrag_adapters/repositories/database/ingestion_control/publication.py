"""Publication and retirement of document versions in the ingestion control plane."""

from __future__ import annotations

from sqlalchemy import select, update

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_core.base import utc_now
from harborrag_core.contracts import HarborConflictError, HarborNotFoundError
from harborrag_core.ingestion import (
    DocumentRetirementResult,
    DocumentVersionState,
    PublicationResult,
)
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId

from .reliability import open_cleanup_job
from .schema import DOCUMENT_VERSIONS, DOCUMENTS
from .summary_intent import invalidate_summary_scope, lock_summary_tenant
from .topology.intent import enqueue_intent


class DocumentVersionPublisher:
    """Atomically select the sole authoritative document version in Postgres."""

    def __init__(self, client: SQLAlchemyDBClient, *, summaries_enabled: bool = True) -> None:
        self._client = client
        # Off when summarization is disabled: publishing then neither takes the
        # summary tenant lock nor marks summary scopes dirty. Re-enabling it
        # needs a summary backfill to catch up; the CLI command for it was removed in v2.0.0.
        self._summaries_enabled = summaries_enabled

    async def publish(
        self,
        *,
        document_id: str,
        candidate_document_version_id: str,
    ) -> PublicationResult:
        """Make a verified version the document's active one and retire the one before it."""
        async with self._client.sessions.begin() as session:
            tenant = (
                await session.execute(
                    select(DOCUMENTS.c.tenant_id).where(DOCUMENTS.c.document_id == document_id)
                )
            ).scalar_one_or_none()
            if tenant is not None and self._summaries_enabled:
                await lock_summary_tenant(session, tenant)
            document_result = await session.execute(
                select(DOCUMENTS).where(DOCUMENTS.c.document_id == document_id).with_for_update()
            )
            document = document_result.mappings().one_or_none()
            if document is None:
                raise HarborNotFoundError(f"document does not exist: {document_id}")
            candidate_result = await session.execute(
                select(DOCUMENT_VERSIONS)
                .where(
                    DOCUMENT_VERSIONS.c.document_version_id == candidate_document_version_id,
                    DOCUMENT_VERSIONS.c.document_id == document_id,
                )
                .with_for_update()
            )
            candidate = candidate_result.mappings().one_or_none()
            if candidate is None:
                raise HarborNotFoundError(
                    f"document version does not exist: {candidate_document_version_id}"
                )
            current_active = document["active_document_version_id"]
            candidate_state = DocumentVersionState(candidate["status"])
            if (
                candidate_state == DocumentVersionState.ACTIVE
                and current_active == candidate_document_version_id
            ):
                await enqueue_intent(session, document, candidate_document_version_id)
                return PublicationResult(
                    document_id=DocumentId(document_id),
                    active_document_version_id=DocumentVersionId(candidate_document_version_id),
                    replayed=True,
                )
            if candidate_state != DocumentVersionState.VERIFIED:
                raise HarborConflictError("only a VERIFIED document version can be published")

            now = utc_now()
            retired_version_id = (
                current_active
                if current_active is not None and current_active != candidate_document_version_id
                else None
            )
            if retired_version_id is not None:
                await session.execute(
                    update(DOCUMENT_VERSIONS)
                    .where(
                        DOCUMENT_VERSIONS.c.document_version_id == retired_version_id,
                        DOCUMENT_VERSIONS.c.document_id == document_id,
                        DOCUMENT_VERSIONS.c.status == DocumentVersionState.ACTIVE.value,
                    )
                    .values(
                        status=DocumentVersionState.RETIRED.value,
                        retired_at=now,
                        updated_at=now,
                    )
                )
            await session.execute(
                update(DOCUMENT_VERSIONS)
                .where(DOCUMENT_VERSIONS.c.document_version_id == candidate_document_version_id)
                .values(
                    status=DocumentVersionState.ACTIVE.value,
                    activated_at=now,
                    updated_at=now,
                )
            )
            await session.execute(
                update(DOCUMENTS)
                .where(DOCUMENTS.c.document_id == document_id)
                .values(
                    active_document_version_id=candidate_document_version_id,
                    source_scope_id=candidate["source_scope_id"],
                    updated_at=now,
                )
            )
            cleanup_created = False
            if self._summaries_enabled:
                for scope_id in sorted({document["source_scope_id"], candidate["source_scope_id"]}):
                    await invalidate_summary_scope(session, document["tenant_id"], scope_id)
            await enqueue_intent(
                session,
                {
                    "tenant_id": document["tenant_id"],
                    "document_id": document_id,
                    "source_scope_id": candidate["source_scope_id"],
                },
                candidate_document_version_id,
            )
            if retired_version_id is not None:
                cleanup_created = await open_cleanup_job(
                    session,
                    document_id=document_id,
                    document_version_id=retired_version_id,
                    now=now,
                )
            return PublicationResult(
                document_id=DocumentId(document_id),
                active_document_version_id=DocumentVersionId(candidate_document_version_id),
                retired_document_version_id=(
                    DocumentVersionId(retired_version_id)
                    if retired_version_id is not None
                    else None
                ),
                cleanup_job_created=cleanup_created,
            )

    async def retire_removed(
        self,
        *,
        document_id: str,
    ) -> DocumentRetirementResult:
        """Retire one removed source without deleting canonical artifacts."""
        async with self._client.sessions.begin() as session:
            tenant = (
                await session.execute(
                    select(DOCUMENTS.c.tenant_id).where(DOCUMENTS.c.document_id == document_id)
                )
            ).scalar_one_or_none()
            if tenant is not None and self._summaries_enabled:
                await lock_summary_tenant(session, tenant)
            result = await session.execute(
                select(DOCUMENTS).where(DOCUMENTS.c.document_id == document_id).with_for_update()
            )
            document = result.mappings().one_or_none()
            if document is None:
                return DocumentRetirementResult(
                    document_id=DocumentId(document_id),
                    replayed=True,
                )
            active_version = document["active_document_version_id"]
            if active_version is None:
                return DocumentRetirementResult(
                    document_id=DocumentId(document_id),
                    replayed=True,
                )
            now = utc_now()
            await session.execute(
                update(DOCUMENT_VERSIONS)
                .where(
                    DOCUMENT_VERSIONS.c.document_version_id == active_version,
                    DOCUMENT_VERSIONS.c.document_id == document_id,
                    DOCUMENT_VERSIONS.c.status == DocumentVersionState.ACTIVE.value,
                )
                .values(
                    status=DocumentVersionState.RETIRED.value,
                    retired_at=now,
                    updated_at=now,
                )
            )
            await session.execute(
                update(DOCUMENTS)
                .where(DOCUMENTS.c.document_id == document_id)
                .values(active_document_version_id=None, updated_at=now)
            )
            cleanup_created = await open_cleanup_job(
                session,
                document_id=document_id,
                document_version_id=active_version,
                now=now,
            )
            if self._summaries_enabled:
                await invalidate_summary_scope(
                    session, document["tenant_id"], document["source_scope_id"]
                )
            return DocumentRetirementResult(
                document_id=DocumentId(document_id),
                retired_document_version_id=DocumentVersionId(active_version),
                cleanup_job_created=cleanup_created,
            )
