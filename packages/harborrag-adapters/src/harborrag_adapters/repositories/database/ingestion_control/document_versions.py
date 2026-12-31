"""SQL implementation of the document-version port: candidates and guarded transitions.

A version's identity and its artifact references never change once stored, and nor do
a document's labels once written.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

from sqlalchemy import Insert, Update, insert, select, update
from sqlalchemy.engine import CursorResult, RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_core.base import utc_now
from harborrag_core.contracts import (
    HarborConflictError,
    HarborNotFoundError,
    HarborValidationError,
)
from harborrag_core.contracts.errors import MappingGap, SourceMappingError
from harborrag_core.domain.document_ref import DocumentIdentity
from harborrag_core.ingestion import (
    ActiveDocumentVersion,
    ActiveSourceDocument,
    ArtifactReference,
    DocumentVersionCandidate,
    DocumentVersionSnapshot,
    DocumentVersionState,
    ProjectionManifest,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.invariants import HarborInvariantError

from .document_version_access import DocumentVersionReader, DocumentVersionReplay
from .document_version_mapping import (
    new_document_labels,
    refuses_document_labels,
    validate_candidate_identity,
    validate_document_labels,
    validate_document_source,
    validate_immutable_version,
)
from .row_values import DatabaseRow
from .schema import (
    DOCUMENT_VERSIONS,
    DOCUMENTS,
    PROJECTION_MANIFESTS,
)

_ALLOWED_TRANSITIONS: dict[DocumentVersionState, frozenset[DocumentVersionState]] = {
    DocumentVersionState.PENDING: frozenset(
        {
            DocumentVersionState.RAW_CAPTURED,
            DocumentVersionState.CANONICAL_READY,
            DocumentVersionState.FAILED,
        }
    ),
    DocumentVersionState.RAW_CAPTURED: frozenset(
        {DocumentVersionState.CANONICAL_READY, DocumentVersionState.FAILED}
    ),
    DocumentVersionState.CANONICAL_READY: frozenset(
        {DocumentVersionState.CHUNKS_READY, DocumentVersionState.FAILED}
    ),
    DocumentVersionState.CHUNKS_READY: frozenset(
        {DocumentVersionState.REPRESENTATIONS_READY, DocumentVersionState.FAILED}
    ),
    DocumentVersionState.REPRESENTATIONS_READY: frozenset(
        {DocumentVersionState.PROJECTIONS_STAGED, DocumentVersionState.FAILED}
    ),
    DocumentVersionState.PROJECTIONS_STAGED: frozenset(
        {DocumentVersionState.VERIFIED, DocumentVersionState.FAILED}
    ),
    DocumentVersionState.VERIFIED: frozenset(
        {DocumentVersionState.ACTIVE, DocumentVersionState.FAILED}
    ),
    DocumentVersionState.ACTIVE: frozenset({DocumentVersionState.RETIRED}),
    DocumentVersionState.RETIRED: frozenset(),
    DocumentVersionState.FAILED: frozenset(),
    DocumentVersionState.PURGING: frozenset(),
    DocumentVersionState.PURGED: frozenset(),
}
"""States ``transition`` may move each state to.

PURGING and PURGED are reached only through the retention purge, never through ``transition``.
"""

_ARTIFACT_COLUMNS = frozenset(
    {
        "raw_artifact",
        "raw_metadata_artifact",
        "canonical_artifact",
        "chunk_artifact",
        "chunk_index_artifact",
        "relation_artifact",
        "representation_artifact",
    }
)


class DocumentVersionRepository:
    """Persist immutable version metadata and guarded business-state transitions.

    Args:
        client: Connected client of the control-plane database.
    """

    def __init__(self, client: SQLAlchemyDBClient) -> None:
        self._client = client
        self._reader = DocumentVersionReader(client)
        self._replay = DocumentVersionReplay(client, self._reader)

    async def create_candidate(self, candidate: DocumentVersionCandidate) -> DocumentVersionState:
        """Register a PENDING candidate, creating its document row on first sight.

        A new row is written with the candidate's labels, and a row without labels gains
        them in the same transaction. A row with other labels is never changed.

        Args:
            candidate: The candidate to register.

        Returns:
            PENDING for a new version, otherwise the stored version's state.

        Raises:
            SourceLabelsInvalidError: The labels differ from the row's, or belong to
                another tenant than the source item (``DOCUMENT_MISMATCH``).
            SourceMappingError: The labels name no source of their project and tenant
                (``SOURCE_MISSING``).
            HarborConflictError: A stored version with this ID differs from the candidate,
                or the document row changed during the registration.
        """
        validate_candidate_identity(candidate)
        if candidate.state != DocumentVersionState.PENDING:
            raise HarborValidationError("new document versions must begin in PENDING")
        now = utc_now()
        async with self._client.sessions.begin() as session:
            await _register_document(session, candidate, now=now)
            version_result = await session.execute(
                select(DOCUMENT_VERSIONS).where(
                    DOCUMENT_VERSIONS.c.document_version_id == str(candidate.document_version_id)
                )
            )
            existing = version_result.mappings().one_or_none()
            if existing is not None:
                validate_immutable_version(existing, candidate)
                return DocumentVersionState(existing["status"])
            await session.execute(
                insert(DOCUMENT_VERSIONS).values(
                    document_version_id=str(candidate.document_version_id),
                    source_scope_id=candidate.source_identity.source_scope_id,
                    document_id=str(candidate.document_id),
                    canonical_content_hash=candidate.fingerprints.canonical_content_hash,
                    retrieval_metadata_hash=candidate.fingerprints.retrieval_metadata_hash,
                    processing_fingerprint=candidate.fingerprints.processing_fingerprint,
                    admission_change_key=candidate.fingerprints.admission_change_key,
                    status=DocumentVersionState.PENDING.value,
                    created_at=candidate.created_at or now,
                    updated_at=now,
                )
            )
        return DocumentVersionState.PENDING

    async def transition(
        self,
        document_version_id: str,
        target: DocumentVersionState,
        *,
        artifact_column: str | None = None,
        artifact: ArtifactReference | None = None,
    ) -> None:
        """Move a version to ``target`` along an allowed transition.

        A repeated transition only fills an artifact reference that is still missing.
        """
        if (artifact_column is None) != (artifact is None):
            raise ValueError("artifact column and reference must be supplied together")
        if artifact_column is not None and artifact_column not in _ARTIFACT_COLUMNS:
            raise ValueError(f"unsupported document-version artifact column: {artifact_column}")
        async with self._client.sessions.begin() as session:
            result = await session.execute(
                select(DOCUMENT_VERSIONS)
                .where(DOCUMENT_VERSIONS.c.document_version_id == document_version_id)
                .with_for_update()
            )
            row = result.mappings().one_or_none()
            if row is None:
                raise HarborNotFoundError(f"document version does not exist: {document_version_id}")
            current = DocumentVersionState(row["status"])
            if current == target:
                await self._attach_replayed_artifact(
                    session,
                    row=row,
                    document_version_id=document_version_id,
                    artifact_column=artifact_column,
                    artifact=artifact,
                )
                return
            if target not in _ALLOWED_TRANSITIONS[current]:
                raise HarborConflictError(
                    f"invalid document-version transition: {current.value} -> {target.value}"
                )
            values: dict[str, object] = {"status": target.value, "updated_at": utc_now()}
            if artifact_column is not None:
                if artifact is None:
                    raise HarborInvariantError("artifact must not be None here")
                existing_artifact = row[artifact_column]
                serialized = artifact.model_dump(mode="json")
                if existing_artifact is not None and existing_artifact != serialized:
                    raise HarborConflictError("document-version artifacts are immutable")
                values[artifact_column] = serialized
            await session.execute(
                update(DOCUMENT_VERSIONS)
                .where(DOCUMENT_VERSIONS.c.document_version_id == document_version_id)
                .values(**values)
            )

    @staticmethod
    async def _attach_replayed_artifact(
        session: AsyncSession,
        *,
        row: DatabaseRow,
        document_version_id: str,
        artifact_column: str | None,
        artifact: ArtifactReference | None,
    ) -> None:
        if artifact_column is None or artifact is None:
            return
        serialized = artifact.model_dump(mode="json")
        existing = row[artifact_column]
        if existing is not None and existing != serialized:
            raise HarborConflictError(
                "a replay attempted to replace an immutable artifact reference"
            )
        if existing is None:
            await session.execute(
                update(DOCUMENT_VERSIONS)
                .where(DOCUMENT_VERSIONS.c.document_version_id == document_version_id)
                .values(
                    **{
                        artifact_column: serialized,
                        "updated_at": utc_now(),
                    }
                )
            )

    async def save_projection_manifest(self, manifest: ProjectionManifest) -> None:
        """Store a manifest once; a different one for the same version is a conflict."""
        serialized = manifest.model_dump(mode="json")
        now = utc_now()
        async with self._client.sessions.begin() as session:
            result = await session.execute(
                select(PROJECTION_MANIFESTS).where(
                    PROJECTION_MANIFESTS.c.document_version_id == str(manifest.document_version_id)
                )
            )
            row = result.mappings().one_or_none()
            if row is None:
                await session.execute(
                    insert(PROJECTION_MANIFESTS).values(
                        document_version_id=str(manifest.document_version_id),
                        document_id=str(manifest.document_id),
                        manifest=serialized,
                        created_at=now,
                        updated_at=now,
                    )
                )
                return
            if row["manifest"] != serialized:
                raise HarborConflictError("projection manifests are immutable")

    async def mark_verified(self, document_version_id: str) -> None:
        """Mark a staged version verified, stamping its manifest; repeats are no-ops."""
        async with self._client.sessions.begin() as session:
            manifest = await session.execute(
                select(PROJECTION_MANIFESTS.c.document_version_id).where(
                    PROJECTION_MANIFESTS.c.document_version_id == document_version_id
                )
            )
            if manifest.scalar_one_or_none() is None:
                raise HarborConflictError(
                    "a document version cannot be verified without a projection manifest"
                )
            result = await session.execute(
                select(DOCUMENT_VERSIONS.c.status)
                .where(DOCUMENT_VERSIONS.c.document_version_id == document_version_id)
                .with_for_update()
            )
            status = result.scalar_one_or_none()
            if status is None:
                raise HarborNotFoundError(f"document version does not exist: {document_version_id}")
            current = DocumentVersionState(status)
            if current in {
                DocumentVersionState.VERIFIED,
                DocumentVersionState.ACTIVE,
            }:
                return
            if DocumentVersionState.VERIFIED not in _ALLOWED_TRANSITIONS[current]:
                raise HarborConflictError(
                    f"document version is not ready for verification: {current.value}"
                )
            now = utc_now()
            verified = await session.execute(
                update(DOCUMENT_VERSIONS)
                .where(
                    DOCUMENT_VERSIONS.c.document_version_id == document_version_id,
                    DOCUMENT_VERSIONS.c.status == current.value,
                )
                .values(status=DocumentVersionState.VERIFIED.value, updated_at=now)
            )
            if cast(CursorResult[Any], verified).rowcount != 1:  # an UPDATE yields a cursor result
                raise HarborConflictError("document version status changed during verification")
            await session.execute(
                update(PROJECTION_MANIFESTS)
                .where(PROJECTION_MANIFESTS.c.document_version_id == document_version_id)
                .values(verified_at=now, updated_at=now)
            )

    async def refresh_admission_change_key(
        self,
        document_version_id: str,
        *,
        admission_change_key: str,
    ) -> None:
        """Update the key in one statement that matches the version only while it is ACTIVE."""
        async with self._client.sessions.begin() as session:
            await session.execute(
                update(DOCUMENT_VERSIONS)
                .where(
                    DOCUMENT_VERSIONS.c.document_version_id == document_version_id,
                    DOCUMENT_VERSIONS.c.status == DocumentVersionState.ACTIVE.value,
                )
                .values(admission_change_key=admission_change_key, updated_at=utc_now())
            )

    async def active_versions(
        self,
        document_ids: Sequence[str],
    ) -> dict[str, ActiveDocumentVersion]:
        """Return the active version of each document that has one."""
        return await self._reader.active_versions(document_ids)

    async def document_labels(self, document_ids: Sequence[str]) -> dict[str, SourceLabels]:
        """Return the labels stored on each labelled document, in one statement."""
        return await self._reader.document_labels(document_ids)

    async def document_identities(
        self,
        tenant_id: str,
        document_ids: Sequence[str],
        parent_source_keys: Sequence[str] = (),
    ) -> dict[str, DocumentIdentity]:
        """Return the identity of each document of the tenant, in one statement."""
        return await self._reader.document_identities(tenant_id, document_ids, parent_source_keys)

    async def get_version(
        self,
        document_version_id: str,
    ) -> DocumentVersionSnapshot | None:
        """Return a version, or ``None`` when it is unknown."""
        return await self._reader.get_version(document_version_id)

    async def prepare_replay(
        self,
        document_version_id: str,
    ) -> DocumentVersionState:
        """Restore a failed, retired or purged version so it can be built again."""
        return await self._replay.prepare(document_version_id)

    async def resume_failed(
        self,
        document_version_id: str,
    ) -> DocumentVersionState:
        """Restore a failed version for a replay; any other version keeps its state."""
        return await self._replay.resume_failed(document_version_id)

    async def active_snapshot(
        self,
        document_id: str,
    ) -> DocumentVersionSnapshot | None:
        """Return a document's active version, or ``None`` when none is active."""
        return await self._reader.active_snapshot(document_id)

    async def resolve_active_sources(
        self,
        *,
        tenant_id: str,
        connector_type: str,
        connection_id: str,
        source_item_ids: Sequence[str],
    ) -> dict[str, ActiveSourceDocument]:
        """Return the active document of each source item across one connection's scopes."""
        return await self._reader.resolve_active_sources(
            tenant_id=tenant_id,
            connector_type=connector_type,
            connection_id=connection_id,
            source_item_ids=source_item_ids,
        )

    async def resolve_unambiguous_active_sources(
        self,
        *,
        tenant_id: str,
        connector_type: str,
        source_item_ids: Sequence[str],
    ) -> dict[str, ActiveSourceDocument]:
        """Return the active document of each source item held by exactly one connection."""
        return await self._reader.resolve_unambiguous_active_sources(
            tenant_id=tenant_id,
            connector_type=connector_type,
            source_item_ids=source_item_ids,
        )

    async def active_relation_document_ids(
        self,
        *,
        tenant_id: str,
        processing_fingerprint: str,
        anchor_document_id: str | None = None,
        limit: int = 100_000,
    ) -> tuple[str, ...]:
        """Select one tenant's active documents whose source edges may need endpoint repair.

        Args:
            tenant_id: Tenant whose documents are selected.
            processing_fingerprint: Fingerprint the active version must carry.
            anchor_document_id: Limit the selection to the scopes of this document.
            limit: Maximum documents to return, from 1 to 100000.

        Returns:
            Document IDs in ascending order.
        """
        return await self._reader.active_relation_document_ids(
            tenant_id=tenant_id,
            processing_fingerprint=processing_fingerprint,
            anchor_document_id=anchor_document_id,
            limit=limit,
        )


async def _register_document(
    session: AsyncSession, candidate: DocumentVersionCandidate, *, now: datetime
) -> None:
    """Insert the candidate's ``documents`` row, or check the stored one and fill its labels.

    The stored row stays locked until the transaction ends, where the backend locks rows.

    Args:
        session: The registration's open transaction.
        candidate: The candidate being registered.
        now: Creation time of a new row, and update time of a filled one.

    Raises:
        SourceLabelsInvalidError: The stored row holds other labels, or the labels belong
            to another tenant than the source item.
        SourceMappingError: The labels name no source of their project and tenant.
        HarborConflictError: The row changed or was removed during the registration.
    """
    document = await _locked_document(session, candidate)
    if document is None:
        await _write_document(
            session,
            insert(DOCUMENTS).values(
                document_id=str(candidate.document_id),
                tenant_id=candidate.source_identity.tenant_id,
                source_scope_id=candidate.source_identity.source_scope_id,
                connector_type=candidate.source_identity.connector_type.value,
                connection_id=candidate.source_identity.connection_id,
                source_item_id=candidate.source_identity.source_item_id,
                active_document_version_id=None,
                created_at=now,
                updated_at=now,
                **new_document_labels(candidate),
            ),
            candidate,
        )
        return
    validate_document_source(document, candidate)
    labels = validate_document_labels(document, candidate)
    if labels is None:
        return
    filled = await _write_document(
        session,
        update(DOCUMENTS)
        .where(
            DOCUMENTS.c.document_id == str(candidate.document_id),
            DOCUMENTS.c.project_id.is_(None),
        )
        .values(**labels, updated_at=now),
        candidate,
    )
    if filled != 1:
        await _check_concurrent_fill(session, candidate)


async def _locked_document(
    session: AsyncSession, candidate: DocumentVersionCandidate
) -> RowMapping | None:
    """Read the candidate's ``documents`` row, locking it where the backend locks rows."""
    result = await session.execute(
        select(DOCUMENTS)
        .where(DOCUMENTS.c.document_id == str(candidate.document_id))
        .with_for_update()
    )
    return result.mappings().one_or_none()


async def _write_document(
    session: AsyncSession, statement: Insert | Update, candidate: DocumentVersionCandidate
) -> int:
    """Run an insert or update of the candidate's ``documents`` row.

    Args:
        session: The registration's open transaction.
        statement: The write, which sets the candidate's labels when it has some.
        candidate: The candidate being registered.

    Returns:
        How many rows the write changed.

    Raises:
        SourceMappingError: The labels name no source of their project and tenant.
    """
    try:
        result = await session.execute(statement)
    except IntegrityError as error:
        if candidate.labels is not None and refuses_document_labels(error):
            raise SourceMappingError(MappingGap.SOURCE_MISSING) from error
        raise
    return cast(CursorResult[Any], result).rowcount  # an INSERT or UPDATE yields a cursor result


async def _check_concurrent_fill(
    session: AsyncSession, candidate: DocumentVersionCandidate
) -> None:
    """Compare the labels another registration wrote after this one read the row.

    SQLite takes no row lock, so a concurrent registration can fill the row between this
    one's read and its fill, which then changes no row. The same labels are accepted.

    Args:
        session: The registration's open transaction.
        candidate: The candidate whose fill changed no row.

    Raises:
        SourceLabelsInvalidError: The row now holds other labels (``DOCUMENT_MISMATCH``).
        HarborConflictError: The row was removed, or is still unlabelled.
    """
    document = await _locked_document(session, candidate)
    if document is None or validate_document_labels(document, candidate) is not None:
        raise HarborConflictError("the document changed during its registration")
