"""SQL implementation of the label backfill's PostgreSQL port.

Every read is scoped by tenant inside the statement. A store failure is translated to
``HarborUnavailableError`` and never turned into an empty value. ``fill_missing`` is the
only write, and it joins ``sources`` exactly as migration 0054 does.

Typical usage example:

    reader = SqlDocumentLabelReader(client)
    summary = await reader.summary(tenant_id)
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any, Final, cast

from sqlalchemy import and_, exists, func, select, union, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_adapters.repositories.database.control_plane.schemas import SourceRow
from harborrag_adapters.repositories.database.control_plane.schemas_access import TenantRow
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ports.labels import (
    LabelPage,
    LabelSummary,
    SourceLabelCount,
    UnmappedConnection,
)

from .schema import DOCUMENT_VERSIONS, DOCUMENTS, PROJECTION_MANIFESTS, SOURCE_SCOPES
from .topology.schema import TOPOLOGY_BUILDS, TOPOLOGY_JOBS

_UNAVAILABLE: Final = "document labels are unavailable"
_EVIDENCE_POINT_IDS: Final = "evidence_point_ids"
_SOURCES = SourceRow.__table__
_TENANTS = TenantRow.__table__


class SqlDocumentLabelReader:
    """``DocumentLabelReaderPort`` over the ingestion-control tables.

    Args:
        client: Connected client of the control-plane database.
    """

    def __init__(self, client: SQLAlchemyDBClient) -> None:
        self._client = client

    async def tenant_exists(self, tenant_id: str) -> bool:
        """Return whether the tenant has a ``tenants`` row.

        Args:
            tenant_id: Tenant to look up.

        Returns:
            True when the row exists.

        Raises:
            HarborUnavailableError: The database cannot be reached or read.
        """
        statement = select(_TENANTS.c.tenant_id).where(_TENANTS.c.tenant_id == tenant_id)
        try:
            async with self._client.sessions() as session:
                found = (await session.execute(statement)).first()
        except (SQLAlchemyError, OSError) as exc:
            raise HarborUnavailableError(_UNAVAILABLE) from exc
        return found is not None

    async def summary(self, tenant_id: str, *, source_ids: Collection[str] = ()) -> LabelSummary:
        """Count a tenant's labelled documents per source and its unmapped documents.

        Runs three statements in one transaction: counts per source and project, the
        source scopes per source, and the NULL-label documents per connection. A source's
        scopes are those of its documents and every scope its connection was ingested under:
        a document keeps only its last scope, but the graph still holds the earlier ones.

        Args:
            tenant_id: Tenant to summarise.
            source_ids: Restrict the labelled sources to these IDs; empty means all.

        Returns:
            The per-source counts and the unmapped connections.

        Raises:
            HarborUnavailableError: The database cannot be reached or read.
        """
        labelled = [DOCUMENTS.c.tenant_id == tenant_id, DOCUMENTS.c.source_id.is_not(None)]
        if source_ids:
            labelled.append(DOCUMENTS.c.source_id.in_(tuple(source_ids)))
        counts = (
            select(
                DOCUMENTS.c.source_id,
                DOCUMENTS.c.project_id,
                func.count().label("documents"),
            )
            .where(*labelled)
            .group_by(DOCUMENTS.c.source_id, DOCUMENTS.c.project_id)
            .order_by(DOCUMENTS.c.source_id)
        )
        scopes = union(
            select(DOCUMENTS.c.source_id, DOCUMENTS.c.source_scope_id).where(*labelled),
            select(_SOURCES.c.id, SOURCE_SCOPES.c.source_scope_id)
            .join(
                _SOURCES,
                and_(
                    _SOURCES.c.tenant_id == SOURCE_SCOPES.c.tenant_id,
                    _SOURCES.c.source_key == SOURCE_SCOPES.c.connection_id,
                ),
            )
            .where(SOURCE_SCOPES.c.tenant_id == tenant_id),
        )
        unmapped = (
            select(DOCUMENTS.c.connection_id, func.count())
            .where(DOCUMENTS.c.tenant_id == tenant_id, DOCUMENTS.c.source_id.is_(None))
            .group_by(DOCUMENTS.c.connection_id)
            .order_by(DOCUMENTS.c.connection_id)
        )
        try:
            async with self._client.sessions() as session:
                count_rows = (await session.execute(counts)).all()
                scope_rows = (await session.execute(scopes)).all()
                unmapped_rows = (await session.execute(unmapped)).all()
        except (SQLAlchemyError, OSError) as exc:
            raise HarborUnavailableError(_UNAVAILABLE) from exc
        scopes_of: dict[str, list[str]] = {}
        for source_id, source_scope_id in sorted(map(tuple, scope_rows)):
            scopes_of.setdefault(source_id, []).append(source_scope_id)
        return LabelSummary(
            tenant_id=tenant_id,
            sources=tuple(
                SourceLabelCount(
                    labels=SourceLabels(tenant_id, project_id, source_id),
                    documents=documents,
                    source_scope_ids=tuple(scopes_of.get(source_id, ())),
                )
                for source_id, project_id, documents in count_rows
            ),
            unmapped=tuple(
                UnmappedConnection(connection_id, documents)
                for connection_id, documents in unmapped_rows
            ),
        )

    async def page(
        self, tenant_id: str, source_id: str, *, after: str | None, limit: int
    ) -> LabelPage:
        """Read one page of a source's documents, in ascending document ID order.

        Versions come from ``document_versions``, builds from ``topology_builds`` joined to
        the ``topology_jobs`` of the page's documents, and the expected points from the
        manifests of the documents' active versions.

        Args:
            tenant_id: Tenant that owns the source.
            source_id: ``sources.id`` whose documents are read.
            after: Document ID cursor; only later documents are returned. None starts over.
            limit: Maximum documents in the page.

        Returns:
            The page; empty when no document remains.

        Raises:
            HarborUnavailableError: The database cannot be reached or read, or an active
                version's manifest lists its evidence points in an unreadable shape.
        """
        documents = select(DOCUMENTS.c.document_id, DOCUMENTS.c.active_document_version_id).where(
            DOCUMENTS.c.tenant_id == tenant_id, DOCUMENTS.c.source_id == source_id
        )
        if after is not None:
            documents = documents.where(DOCUMENTS.c.document_id > after)
        documents = documents.order_by(DOCUMENTS.c.document_id).limit(limit)
        try:
            async with self._client.sessions() as session:
                document_rows = (await session.execute(documents)).all()
                if not document_rows:
                    return LabelPage((), (), (), (), 0)
                document_ids = tuple(row[0] for row in document_rows)
                versions = (
                    await session.scalars(
                        select(DOCUMENT_VERSIONS.c.document_version_id).where(
                            DOCUMENT_VERSIONS.c.document_id.in_(document_ids)
                        )
                    )
                ).all()
                builds = (
                    await session.scalars(
                        select(TOPOLOGY_BUILDS.c.build_id)
                        .join(TOPOLOGY_JOBS, TOPOLOGY_JOBS.c.job_id == TOPOLOGY_BUILDS.c.job_id)
                        .where(
                            TOPOLOGY_JOBS.c.document_id.in_(document_ids),
                            TOPOLOGY_JOBS.c.tenant_id == tenant_id,
                            TOPOLOGY_BUILDS.c.tenant_id == tenant_id,
                        )
                    )
                ).all()
                manifests = (
                    await session.scalars(
                        select(PROJECTION_MANIFESTS.c.manifest)
                        .join(
                            DOCUMENTS,
                            DOCUMENTS.c.active_document_version_id
                            == PROJECTION_MANIFESTS.c.document_version_id,
                        )
                        .where(DOCUMENTS.c.document_id.in_(document_ids))
                    )
                ).all()
        except (SQLAlchemyError, OSError) as exc:
            raise HarborUnavailableError(_UNAVAILABLE) from exc
        return LabelPage(
            document_ids=document_ids,
            version_ids=tuple(sorted(versions)),
            active_version_ids=tuple(sorted(row[1] for row in document_rows if row[1] is not None)),
            build_ids=tuple(sorted(builds)),
            expected_points=sum(_evidence_points(manifest) for manifest in manifests),
        )

    async def fill_missing(self, tenant_id: str, *, limit: int) -> int:
        """Label up to ``limit`` documents whose labels are NULL, and commit.

        One UPDATE copies ``sources.id`` and ``sources.project_id`` onto the documents whose
        ``(tenant_id, connection_id)`` equals a source's ``(tenant_id, source_key)``. Safe
        to call again. The count is the UPDATE's row count, which SQLAlchemy reports only
        on the cursor result an UPDATE returns, so the result is cast to that type.

        Args:
            tenant_id: Tenant whose documents are labelled.
            limit: Maximum documents labelled by this call.

        Returns:
            Documents labelled; 0 when none is left to label.

        Raises:
            HarborUnavailableError: The database cannot be reached or written.
        """
        candidate = DOCUMENTS.alias("candidate")
        own_source = and_(
            _SOURCES.c.tenant_id == DOCUMENTS.c.tenant_id,
            _SOURCES.c.source_key == DOCUMENTS.c.connection_id,
        )
        candidate_source = and_(
            _SOURCES.c.tenant_id == candidate.c.tenant_id,
            _SOURCES.c.source_key == candidate.c.connection_id,
        )
        chosen = (
            select(candidate.c.document_id)
            .where(
                candidate.c.tenant_id == tenant_id,
                candidate.c.source_id.is_(None),
                exists().where(candidate_source),
            )
            .order_by(candidate.c.document_id)
            .limit(limit)
        )
        statement = (
            update(DOCUMENTS)
            .where(DOCUMENTS.c.document_id.in_(chosen), DOCUMENTS.c.source_id.is_(None))
            .values(
                source_id=select(_SOURCES.c.id).where(own_source).scalar_subquery(),
                project_id=select(_SOURCES.c.project_id).where(own_source).scalar_subquery(),
            )
        )
        try:
            async with self._client.sessions() as session, session.begin():
                result = await session.execute(statement)
        except (SQLAlchemyError, OSError) as exc:
            raise HarborUnavailableError(_UNAVAILABLE) from exc
        return cast(CursorResult[Any], result).rowcount


def _evidence_points(manifest: object) -> int:
    """Count the evidence points a stored manifest lists; a missing key lists none."""
    if not isinstance(manifest, dict):
        raise HarborUnavailableError("projection manifest is unreadable")
    points: object = manifest.get(_EVIDENCE_POINT_IDS, [])
    if not isinstance(points, Sequence) or isinstance(points, str):
        raise HarborUnavailableError("projection manifest is unreadable")
    return len(points)
