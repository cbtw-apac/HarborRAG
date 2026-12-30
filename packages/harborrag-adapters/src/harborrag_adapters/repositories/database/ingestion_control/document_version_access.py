"""SQL reads of documents and their versions, and the restore of versions for a replay."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from sqlalchemy import ColumnElement, or_, select, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_core.base import utc_now
from harborrag_core.contracts import HarborNotFoundError
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.domain.document_ref import DocumentIdentity
from harborrag_core.ingestion import (
    ActiveDocumentVersion,
    ActiveSourceDocument,
    CleanupJobState,
    DocumentVersionSnapshot,
    DocumentVersionState,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId

from .document_version_mapping import replay_state_from_row, snapshot_from_row
from .row_values import DatabaseRow, required_mapping, required_text
from .schema import (
    DOCUMENT_VERSIONS,
    DOCUMENTS,
    PROJECTION_CLEANUP_JOBS,
    SOURCE_ITEMS,
)


class DocumentVersionReader:
    """Resolve published and durable document-version views.

    Args:
        client: Connected client of the control-plane database.
    """

    def __init__(self, client: SQLAlchemyDBClient) -> None:
        """Use the control plane's session factory for version reads."""
        self._client = client

    async def active_versions(
        self,
        document_ids: Sequence[str],
    ) -> dict[str, ActiveDocumentVersion]:
        """Return the active version of each document that has one."""
        if not document_ids:
            return {}
        async with self._client.sessions() as session:
            result = await session.execute(
                select(
                    DOCUMENTS.c.document_id,
                    DOCUMENTS.c.active_document_version_id,
                ).where(DOCUMENTS.c.document_id.in_(tuple(document_ids)))
            )
            return {
                row["document_id"]: ActiveDocumentVersion(
                    document_id=row["document_id"],
                    document_version_id=row["active_document_version_id"],
                )
                for row in result.mappings().all()
                if row["active_document_version_id"] is not None
            }

    async def document_labels(self, document_ids: Sequence[str]) -> dict[str, SourceLabels]:
        """Read the labels of the listed documents in one SELECT over ``documents``.

        Rows whose ``project_id`` or ``source_id`` is NULL are filtered out in SQL.
        """
        if not document_ids:
            return {}
        async with self._client.sessions() as session:
            result = await session.execute(
                select(
                    DOCUMENTS.c.document_id,
                    DOCUMENTS.c.tenant_id,
                    DOCUMENTS.c.project_id,
                    DOCUMENTS.c.source_id,
                ).where(
                    DOCUMENTS.c.document_id.in_(tuple(document_ids)),
                    DOCUMENTS.c.project_id.is_not(None),
                    DOCUMENTS.c.source_id.is_not(None),
                )
            )
            return {
                required_text(row, "document_id"): SourceLabels(
                    required_text(row, "tenant_id"),
                    required_text(row, "project_id"),
                    required_text(row, "source_id"),
                )
                for row in result.mappings().all()
            }

    async def document_identities(
        self,
        tenant_id: str,
        document_ids: Sequence[str],
        parent_source_keys: Sequence[str] = (),
    ) -> dict[str, DocumentIdentity]:
        """Read the identity of many documents, and their parents, in one statement.

        The tenant filter applies to every row, so a document of another tenant is never
        returned, and a parent is only matched inside the child's connector and
        connection. A retired parent still matches, because its attachments can stay active after it.
        """
        ids = tuple(dict.fromkeys(document_ids))
        if not ids:
            return {}
        parents = set(parent_source_keys)
        condition: ColumnElement[bool] = DOCUMENTS.c.document_id.in_(ids)
        if parents:
            condition = or_(condition, DOCUMENTS.c.source_item_id.in_(parents))
        async with self._client.sessions() as session:
            result = await session.execute(
                select(
                    DOCUMENTS.c.document_id,
                    DOCUMENTS.c.connector_type,
                    DOCUMENTS.c.connection_id,
                    DOCUMENTS.c.source_scope_id,
                    DOCUMENTS.c.source_item_id,
                ).where(DOCUMENTS.c.tenant_id == tenant_id, condition)
            )
            rows = result.mappings().all()
        # Match the full source identity within this tenant. Share one map per
        # connection so a batch of attachments does not copy every parent per row.
        parent_documents: dict[tuple[str, str], dict[str, str]] = {}
        for row in rows:
            if row["source_item_id"] in parents:
                group = (row["connector_type"], row["connection_id"])
                parent_documents.setdefault(group, {})[row["source_item_id"]] = row["document_id"]
        wanted = set(ids)
        return {
            row["document_id"]: DocumentIdentity(
                document_id=row["document_id"],
                connector_type=row["connector_type"],
                connection_id=row["connection_id"],
                source_scope_id=row["source_scope_id"],
                source_item_id=row["source_item_id"],
                source_item_to_document=parent_documents.get(
                    (row["connector_type"], row["connection_id"]), {}
                ),
            )
            for row in rows
            if row["document_id"] in wanted
        }

    async def get_version(
        self,
        document_version_id: str,
    ) -> DocumentVersionSnapshot | None:
        """Return a version, or ``None`` when it is unknown."""
        async with self._client.sessions() as session:
            result = await session.execute(
                select(DOCUMENT_VERSIONS).where(
                    DOCUMENT_VERSIONS.c.document_version_id == document_version_id
                )
            )
            row = result.mappings().one_or_none()
            return snapshot_from_row(row) if row is not None else None

    async def active_snapshot(
        self,
        document_id: str,
    ) -> DocumentVersionSnapshot | None:
        """Return a document's active version, or ``None`` when none is active."""
        async with self._client.sessions() as session:
            result = await session.execute(
                select(DOCUMENT_VERSIONS)
                .join(
                    DOCUMENTS,
                    DOCUMENTS.c.active_document_version_id
                    == DOCUMENT_VERSIONS.c.document_version_id,
                )
                .where(DOCUMENTS.c.document_id == document_id)
            )
            row = result.mappings().one_or_none()
            return snapshot_from_row(row) if row is not None else None

    async def resolve_active_sources(
        self,
        *,
        tenant_id: str,
        connector_type: str,
        connection_id: str,
        source_item_ids: Sequence[str],
    ) -> dict[str, ActiveSourceDocument]:
        """Resolve relation targets across every scope of one connection.

        Resolution is deliberately not limited to the projecting document's scope. A
        relation target routinely lives in a sibling scope of the same connection -- one
        space or project ingested by a separate scoped run -- and a scope-limited lookup
        left those targets permanently unresolved, so the edge stayed pinned to a
        placeholder built under the wrong scope and could never converge with the real
        node. ``uq_document_source_identity`` makes (tenant, connector, connection,
        source_item) single-valued, so widening to that identity stays unambiguous, and
        ``DOCUMENTS.source_scope_id`` is the authoritative scope the target's own
        projection used.
        """
        rows = await self._active_source_rows(
            tenant_id=tenant_id,
            connector_type=connector_type,
            connection_id=connection_id,
            source_item_ids=source_item_ids,
        )
        return {row["source_item_id"]: _active_source_from_row(row) for row in rows}

    async def resolve_unambiguous_active_sources(
        self,
        *,
        tenant_id: str,
        connector_type: str,
        source_item_ids: Sequence[str],
    ) -> dict[str, ActiveSourceDocument]:
        """Resolve connector-owned targets only when their connection is unique.

        Cross-connector relation URIs identify their connector but do not identify a
        configured connection. The documents table is authoritative for that mapping.
        A target present under more than one connection in the tenant is deliberately
        omitted rather than allowing repair to cross a connection boundary by guessing.
        """
        rows = await self._active_source_rows(
            tenant_id=tenant_id,
            connector_type=connector_type,
            connection_id=None,
            source_item_ids=source_item_ids,
        )
        by_source: dict[str, list[RowMapping]] = {}
        for row in rows:
            by_source.setdefault(required_text(row, "source_item_id"), []).append(row)
        resolved: dict[str, ActiveSourceDocument] = {}
        for source_item_id, candidates in by_source.items():
            identities = {
                (required_text(row, "connection_id"), required_text(row, "document_id"))
                for row in candidates
            }
            if len(identities) == 1:
                resolved[source_item_id] = _active_source_from_row(candidates[-1])
        return resolved

    async def _active_source_rows(
        self,
        *,
        tenant_id: str,
        connector_type: str,
        connection_id: str | None,
        source_item_ids: Sequence[str],
    ) -> tuple[RowMapping, ...]:
        """Return the active source rows of the given source items, in a stable order.

        One document can carry a ``source_items`` row per scope that discovered it. They
        agree on identity and differ only in descriptor, so the duplicates are ordered by
        connection and scope to keep the title stable across repair runs.
        """
        if not source_item_ids:
            return ()
        filters = [
            DOCUMENTS.c.tenant_id == tenant_id,
            DOCUMENTS.c.connector_type == connector_type,
            DOCUMENTS.c.source_item_id.in_(tuple(source_item_ids)),
            SOURCE_ITEMS.c.is_active.is_(True),
            DOCUMENTS.c.active_document_version_id.is_not(None),
        ]
        if connection_id is not None:
            filters.append(DOCUMENTS.c.connection_id == connection_id)
        async with self._client.sessions() as session:
            result = await session.execute(
                select(
                    DOCUMENTS.c.source_item_id,
                    DOCUMENTS.c.source_scope_id,
                    SOURCE_ITEMS.c.descriptor,
                    DOCUMENTS.c.document_id,
                    DOCUMENTS.c.active_document_version_id,
                    DOCUMENTS.c.connection_id,
                )
                .join(SOURCE_ITEMS, SOURCE_ITEMS.c.document_id == DOCUMENTS.c.document_id)
                .where(*filters)
                .order_by(DOCUMENTS.c.connection_id, SOURCE_ITEMS.c.source_scope_id)
            )
            return tuple(result.mappings().all())

    async def active_relation_document_ids(
        self,
        *,
        tenant_id: str,
        processing_fingerprint: str,
        anchor_document_id: str | None = None,
        limit: int = 100_000,
    ) -> tuple[str, ...]:
        """Select one tenant's active documents whose source edges may need endpoint repair."""
        if not tenant_id.strip():
            raise ValueError("relation repair tenant_id must be non-empty")
        if not processing_fingerprint.strip():
            raise ValueError("processing fingerprint must be non-empty")
        if not 1 <= limit <= 100_000:
            raise ValueError("relation repair limit must be between 1 and 100000")
        statement = (
            select(DOCUMENTS.c.document_id)
            .join(SOURCE_ITEMS, SOURCE_ITEMS.c.document_id == DOCUMENTS.c.document_id)
            .join(
                DOCUMENT_VERSIONS,
                DOCUMENT_VERSIONS.c.document_version_id == DOCUMENTS.c.active_document_version_id,
            )
            .where(
                DOCUMENTS.c.tenant_id == tenant_id,
                SOURCE_ITEMS.c.is_active.is_(True),
                DOCUMENT_VERSIONS.c.processing_fingerprint == processing_fingerprint,
            )
        )
        if anchor_document_id is not None:
            anchor_items = SOURCE_ITEMS.alias("relation_repair_anchor")
            anchor_scopes = select(anchor_items.c.source_scope_id).where(
                anchor_items.c.document_id == anchor_document_id,
                anchor_items.c.is_active.is_(True),
            )
            statement = statement.where(SOURCE_ITEMS.c.source_scope_id.in_(anchor_scopes))
        async with self._client.sessions() as session:
            result = await session.execute(
                statement.distinct().order_by(DOCUMENTS.c.document_id).limit(limit)
            )
            return tuple(result.scalars().all())


class DocumentVersionReplay:
    """Restore replayable versions without replacing immutable artifacts.

    Args:
        client: Connected client of the control-plane database.
        reader: Reader of the versions it restores.
    """

    def __init__(
        self,
        client: SQLAlchemyDBClient,
        reader: DocumentVersionReader,
    ) -> None:
        """Share the version reader and database client used by publication."""
        self._client = client
        self._reader = reader

    async def prepare(self, document_version_id: str) -> DocumentVersionState:
        """Restore a failed, retired or purged version and cancel its cleanup.

        A finished cleanup is cancelled too, without a reason code: it says nothing about
        the points the replay writes. A purge or a running cleanup is transient, so those
        raise ``HarborUnavailableError`` and the retried replay succeeds once they finish. A
        purged version has no artifacts left, so it restores to PENDING and the same
        deterministic version ID is rebuilt from the source again.
        """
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
            if current == DocumentVersionState.PURGING:
                raise HarborUnavailableError("document version is being purged")
            if current not in {
                DocumentVersionState.FAILED,
                DocumentVersionState.RETIRED,
                DocumentVersionState.PURGED,
            }:
                return current
            cleanup = await self._locked_cleanup(session, document_version_id)
            if cleanup is not None and cleanup["status"] == CleanupJobState.RUNNING.value:
                raise HarborUnavailableError("document version cleanup is currently running")
            restored = replay_state_from_row(row)
            now = utc_now()
            await session.execute(
                update(DOCUMENT_VERSIONS)
                .where(DOCUMENT_VERSIONS.c.document_version_id == document_version_id)
                .values(status=restored.value, updated_at=now)
            )
            if cleanup is not None:
                await session.execute(
                    update(PROJECTION_CLEANUP_JOBS)
                    .where(PROJECTION_CLEANUP_JOBS.c.cleanup_job_id == cleanup["cleanup_job_id"])
                    .values(
                        status=CleanupJobState.CANCELLED.value,
                        last_error_code=None,
                        completed_at=now,
                        updated_at=now,
                    )
                )
            return restored

    async def resume_failed(self, document_version_id: str) -> DocumentVersionState:
        """Restore a failed version for a replay; any other version keeps its state."""
        snapshot = await self._reader.get_version(document_version_id)
        if snapshot is None:
            raise HarborNotFoundError(f"document version does not exist: {document_version_id}")
        if snapshot.state != DocumentVersionState.FAILED:
            return snapshot.state
        return await self.prepare(document_version_id)

    @staticmethod
    async def _locked_cleanup(
        session: AsyncSession,
        document_version_id: str,
    ) -> RowMapping | None:
        result = await session.execute(
            select(PROJECTION_CLEANUP_JOBS)
            .where(PROJECTION_CLEANUP_JOBS.c.document_version_id == document_version_id)
            .with_for_update()
        )
        return result.mappings().one_or_none()


def _active_source_from_row(row: DatabaseRow) -> ActiveSourceDocument:
    descriptor = required_mapping(row, "descriptor")
    raw_title = descriptor.get("title") or descriptor.get("filename")
    title = str(raw_title).strip() if raw_title is not None else ""
    return ActiveSourceDocument(
        source_item_id=required_text(row, "source_item_id"),
        source_scope_id=required_text(row, "source_scope_id"),
        document_id=DocumentId(required_text(row, "document_id")),
        document_version_id=DocumentVersionId(required_text(row, "active_document_version_id")),
        title=title or None,
        declared_relations=_declared_relations(descriptor),
    )


def _declared_relations(descriptor: Mapping[str, object]) -> tuple[tuple[str, str], ...]:
    """The (predicate, target_id) links a source item's descriptor declares."""
    metadata = descriptor.get("metadata")
    relations = metadata.get("relations") if isinstance(metadata, Mapping) else None
    if not isinstance(relations, (list, tuple)):
        return ()
    declared: list[tuple[str, str]] = []
    for relation in relations:
        if not isinstance(relation, Mapping):
            continue
        predicate = relation.get("predicate")
        target_id = relation.get("target_id")
        if isinstance(predicate, str) and isinstance(target_id, str) and target_id.strip():
            declared.append((predicate, target_id.strip()))
    return tuple(dict.fromkeys(declared))
