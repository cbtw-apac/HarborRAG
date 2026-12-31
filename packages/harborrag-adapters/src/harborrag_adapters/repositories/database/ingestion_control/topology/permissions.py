"""Resolved source-specific ACLs, where unknown, expired and mismatched revisions deny."""

from datetime import datetime
from typing import cast

from sqlalchemy import and_, case, delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Subquery

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_core.base import utc_now
from harborrag_core.contracts import HarborConflictError
from harborrag_core.security.context import AccessContext
from harborrag_core.summaries import SUMMARY_PERMISSION_BLOCKERS
from harborrag_core.topology.permissions import (
    PermissionCoverageCounts,
    PermissionCoverageReport,
    PermissionDependency,
    ResolvedPermissionSnapshot,
)

from ..schema import DOCUMENTS
from ..summary_intent import invalidate_summary_scope, lock_summary_tenant
from ..summary_schema import SUMMARY_SCOPES
from .authorization import authorized_documents, readable_snapshot
from .configuration import lock_indexing_config
from .policy_schema import PERMISSION_GRANTS, PERMISSION_HISTORY, PERMISSION_SNAPSHOTS
from .transactions import topology_transaction

PUBLISHED_SCOPE_LIMIT = 10000
"""Most source scopes one tenant may list as published before the read refuses."""


async def _permission_coverage_counts(
    session: AsyncSession,
    tenant_id: str,
    resource_kind: str,
    resources: Subquery,
    *,
    now: datetime,
) -> PermissionCoverageCounts:
    snapshot = PERMISSION_SNAPSHOTS.alias(f"{resource_kind}_coverage_acl")
    missing = snapshot.c.resource_id.is_(None)
    known = snapshot.c.known.is_(True)
    current = and_(known, snapshot.c.resolved_at <= now, snapshot.c.expires_at > now)
    unknown = and_(snapshot.c.resource_id.is_not(None), snapshot.c.known.is_(False))
    not_yet_valid = and_(known, snapshot.c.resolved_at > now)
    expired = and_(known, snapshot.c.resolved_at <= now, snapshot.c.expires_at <= now)

    def count_when(predicate: ColumnElement[bool]) -> ColumnElement[int]:
        # sqlalchemy types func.coalesce as a generic function, not as the integer column it yields
        return cast(ColumnElement[int], func.coalesce(func.sum(case((predicate, 1), else_=0)), 0))

    row = (
        (
            await session.execute(
                select(
                    func.count(resources.c.resource_id).label("resources"),
                    count_when(current).label("current_snapshots"),
                    count_when(missing).label("missing_snapshots"),
                    count_when(unknown).label("unknown_snapshots"),
                    count_when(not_yet_valid).label("not_yet_valid_snapshots"),
                    count_when(expired).label("expired_snapshots"),
                    count_when(and_(current, snapshot.c.processing_allowed.is_(False))).label(
                        "processing_disallowed_snapshots"
                    ),
                    count_when(and_(current, snapshot.c.public.is_(True))).label(
                        "public_snapshots"
                    ),
                    count_when(and_(current, snapshot.c.public.is_(False))).label(
                        "restricted_snapshots"
                    ),
                ).select_from(
                    resources.outerjoin(
                        snapshot,
                        and_(
                            snapshot.c.tenant_id == tenant_id,
                            snapshot.c.resource_kind == resource_kind,
                            snapshot.c.resource_id == resources.c.resource_id,
                        ),
                    )
                )
            )
        )
        .mappings()
        .one()
    )
    values = {key: int(value) for key, value in row.items()}
    values["coverage_complete"] = values["current_snapshots"] == values["resources"]
    return PermissionCoverageCounts.model_validate(values)


async def permission_dependencies(
    session: AsyncSession, tenant_id: str, source_scope_id: str, document_id: str
) -> tuple[PermissionDependency, ...]:
    """Return the permission dependencies a summary of the document may rely on.

    Both the source and the document snapshot must be known, current and allow
    processing. Otherwise the result is empty.
    """
    rows = (
        (
            await session.execute(
                select(PERMISSION_SNAPSHOTS.c.snapshot).where(
                    PERMISSION_SNAPSHOTS.c.tenant_id == tenant_id,
                    (
                        (PERMISSION_SNAPSHOTS.c.resource_kind == "source")
                        & (PERMISSION_SNAPSHOTS.c.resource_id == source_scope_id)
                    )
                    | (
                        (PERMISSION_SNAPSHOTS.c.resource_kind == "document")
                        & (PERMISSION_SNAPSHOTS.c.resource_id == document_id)
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    snapshots = tuple(ResolvedPermissionSnapshot.model_validate(row) for row in rows)
    now = utc_now()
    if len(snapshots) != 2 or any(
        not value.known
        or not value.processing_allowed
        or value.resolved_at > now
        or value.expires_at <= now
        for value in snapshots
    ):
        return ()
    return tuple(
        sorted((value.dependency for value in snapshots), key=lambda value: value.resource_kind)
    )


class TopologyPermissionOperations:
    """Permission snapshot reads and writes of the topology repository.

    While summarization is off, ``_summaries_enabled`` is False and permission imports leave
    the summary tables alone. They then take no tenant lock and mark no scope dirty.
    """

    _client: SQLAlchemyDBClient
    _summaries_enabled: bool = True

    async def _invalidate_summaries(
        self,
        session: AsyncSession,
        snapshot: ResolvedPermissionSnapshot,
        *,
        changed_revision: bool,
    ) -> None:
        """Mark the snapshot's summary scope dirty when its permissions moved."""
        scope_id = (
            snapshot.resource_id
            if snapshot.resource_kind == "source"
            else (
                await session.execute(
                    select(DOCUMENTS.c.source_scope_id).where(
                        DOCUMENTS.c.tenant_id == snapshot.tenant_id,
                        DOCUMENTS.c.document_id == snapshot.resource_id,
                    )
                )
            ).scalar_one_or_none()
        )
        if scope_id is None:
            return
        blocked_permission = (
            await session.execute(
                select(SUMMARY_SCOPES.c.execution).where(
                    SUMMARY_SCOPES.c.tenant_id == snapshot.tenant_id,
                    SUMMARY_SCOPES.c.source_scope_id == scope_id,
                    SUMMARY_SCOPES.c.execution == "blocked",
                    SUMMARY_SCOPES.c.error_code.in_(SUMMARY_PERMISSION_BLOCKERS),
                )
            )
        ).scalar_one_or_none()
        if changed_revision or blocked_permission is not None:
            await invalidate_summary_scope(session, snapshot.tenant_id, scope_id)

    async def set_permissions(self, snapshot: ResolvedPermissionSnapshot) -> None:
        """Store a permission snapshot as current and keep its revision history.

        A snapshot older than the current one, a changed snapshot under the same revision
        and a retired revision are refused as conflicts. A moved revision or validity marks
        the summary scope dirty while summarization is on.
        """
        async with topology_transaction(self._client) as session:
            if self._summaries_enabled:
                await lock_summary_tenant(session, snapshot.tenant_id)
            await lock_indexing_config(session, snapshot.tenant_id)
            predicate = (
                PERMISSION_SNAPSHOTS.c.tenant_id == snapshot.tenant_id,
                PERMISSION_SNAPSHOTS.c.resource_kind == snapshot.resource_kind,
                PERMISSION_SNAPSHOTS.c.resource_id == snapshot.resource_id,
            )
            previous = (
                await session.execute(select(PERMISSION_SNAPSHOTS.c.snapshot).where(*predicate))
            ).scalar_one_or_none()
            if previous is not None:
                before = ResolvedPermissionSnapshot.model_validate(previous)
                if snapshot.resolved_at < before.resolved_at:
                    raise HarborConflictError("permission synchronization cannot move backwards")
                if before.revision == snapshot.revision and before.model_dump(
                    exclude={"resolved_at", "expires_at"}
                ) != snapshot.model_dump(exclude={"resolved_at", "expires_at"}):
                    raise HarborConflictError(
                        "changed effective permissions require a new revision"
                    )
            old_revision = (
                await session.execute(
                    select(PERMISSION_HISTORY.c.revision).where(
                        PERMISSION_HISTORY.c.tenant_id == snapshot.tenant_id,
                        PERMISSION_HISTORY.c.resource_kind == snapshot.resource_kind,
                        PERMISSION_HISTORY.c.resource_id == snapshot.resource_id,
                        PERMISSION_HISTORY.c.revision == snapshot.revision,
                    )
                )
            ).scalar_one_or_none()
            if old_revision is not None and (
                previous is None or previous["revision"] != snapshot.revision
            ):
                raise HarborConflictError(
                    "a retired permission revision cannot become current again"
                )
            if old_revision is None:
                await session.execute(
                    insert(PERMISSION_HISTORY).values(
                        tenant_id=snapshot.tenant_id,
                        resource_kind=snapshot.resource_kind,
                        resource_id=snapshot.resource_id,
                        revision=snapshot.revision,
                        snapshot=snapshot.model_dump(mode="json"),
                    )
                )
            await session.execute(delete(PERMISSION_SNAPSHOTS).where(*predicate))
            await session.execute(
                insert(PERMISSION_SNAPSHOTS).values(
                    tenant_id=snapshot.tenant_id,
                    resource_kind=snapshot.resource_kind,
                    resource_id=snapshot.resource_id,
                    revision=snapshot.revision,
                    known=snapshot.known,
                    processing_allowed=snapshot.processing_allowed,
                    public=snapshot.public,
                    resolved_at=snapshot.resolved_at,
                    expires_at=snapshot.expires_at,
                    snapshot=snapshot.model_dump(mode="json"),
                )
            )
            await session.execute(
                delete(PERMISSION_GRANTS).where(
                    PERMISSION_GRANTS.c.tenant_id == snapshot.tenant_id,
                    PERMISSION_GRANTS.c.resource_kind == snapshot.resource_kind,
                    PERMISSION_GRANTS.c.resource_id == snapshot.resource_id,
                )
            )
            principals = set(snapshot.allowed_principal_ids) | set(snapshot.denied_principal_ids)
            changed_revision = previous is None or previous["revision"] != snapshot.revision
            changed_validity = previous is not None and (
                previous["resolved_at"] != snapshot.resolved_at
                or previous["expires_at"] != snapshot.expires_at
            )
            if self._summaries_enabled and (changed_revision or changed_validity):
                await self._invalidate_summaries(
                    session, snapshot, changed_revision=changed_revision
                )
            if principals:
                await session.execute(
                    insert(PERMISSION_GRANTS),
                    [
                        {
                            "tenant_id": snapshot.tenant_id,
                            "resource_kind": snapshot.resource_kind,
                            "resource_id": snapshot.resource_id,
                            "principal_id": principal,
                            "allowed": principal in snapshot.allowed_principal_ids,
                            "denied": principal in snapshot.denied_principal_ids,
                        }
                        for principal in sorted(principals)
                    ],
                )

    async def permission_coverage(self, tenant_id: str) -> PermissionCoverageReport:
        """Report ACL coverage for active corpus resources without returning identifiers."""
        active_documents = (
            select(DOCUMENTS.c.document_id.label("resource_id"))
            .where(
                DOCUMENTS.c.tenant_id == tenant_id,
                DOCUMENTS.c.active_document_version_id.is_not(None),
            )
            .subquery("active_permission_documents")
        )
        active_sources = (
            select(DOCUMENTS.c.source_scope_id.label("resource_id"))
            .where(
                DOCUMENTS.c.tenant_id == tenant_id,
                DOCUMENTS.c.active_document_version_id.is_not(None),
            )
            .distinct()
            .subquery("active_permission_sources")
        )
        checked_at = utc_now()
        async with self._client.sessions() as session:
            sources = await _permission_coverage_counts(
                session, tenant_id, "source", active_sources, now=checked_at
            )
            documents = await _permission_coverage_counts(
                session, tenant_id, "document", active_documents, now=checked_at
            )
        corpus_present = sources.resources > 0 and documents.resources > 0
        snapshot_coverage_complete = (
            corpus_present and sources.coverage_complete and documents.coverage_complete
        )
        return PermissionCoverageReport(
            tenant_id=tenant_id,
            checked_at=checked_at,
            sources=sources,
            documents=documents,
            corpus_present=corpus_present,
            snapshot_coverage_complete=snapshot_coverage_complete,
            processing_permission_complete=(
                snapshot_coverage_complete
                and sources.processing_disallowed_snapshots == 0
                and documents.processing_disallowed_snapshots == 0
            ),
        )

    async def allowed_document_ids(
        self, tenant_id: str, *, access: AccessContext | None, limit: int = 10000
    ) -> tuple[str, ...]:
        """Enumerate the documents ``access`` may read, refusing more than the bound."""
        bound = max(1, min(limit, 10000))
        async with self._client.sessions() as session:
            values = (
                (
                    await session.execute(
                        authorized_documents(tenant_id, access)
                        .order_by("document_id")
                        .limit(bound + 1)
                    )
                )
                .mappings()
                .all()
            )
        if len(values) > bound:
            raise HarborConflictError(
                "authorized document enumeration exceeds the configured budget"
            )
        return tuple(str(value["document_id"]) for value in values)

    async def allowed_source_scope_ids(
        self, tenant_id: str, *, access: AccessContext | None, limit: int = 10000
    ) -> tuple[str, ...]:
        """Enumerate readable source scopes for a pre-query graph ACL."""
        if access is None:
            return ()
        if str(access.tenant_id) != tenant_id:
            return ()
        bound = max(1, min(limit, 10000))
        source = PERMISSION_SNAPSHOTS.alias("readable_source_acl")
        async with self._client.sessions() as session:
            values = (
                (
                    await session.execute(
                        select(source.c.resource_id)
                        .where(
                            source.c.tenant_id == tenant_id,
                            source.c.resource_kind == "source",
                            readable_snapshot(source, access),
                        )
                        .order_by(source.c.resource_id)
                        .limit(bound + 1)
                    )
                )
                .scalars()
                .all()
            )
        if len(values) > bound:
            raise HarborConflictError("authorized source enumeration exceeds the configured budget")
        return tuple(str(value) for value in values)

    async def published_source_scope_ids(self, tenant_id: str) -> tuple[str, ...]:
        """Return each source scope of the tenant that holds a published document, in order.

        A system read for shared summary processing, which takes no caller. A scope counts
        while one of its documents has an active version.

        Args:
            tenant_id: Tenant whose scopes are listed.

        Returns:
            The scope IDs, each once, ordered by ID.

        Raises:
            HarborConflictError: The tenant has more such scopes than
                ``PUBLISHED_SCOPE_LIMIT``.
        """
        async with self._client.sessions() as session:
            values = (
                (
                    await session.execute(
                        select(DOCUMENTS.c.source_scope_id)
                        .where(
                            DOCUMENTS.c.tenant_id == tenant_id,
                            DOCUMENTS.c.active_document_version_id.is_not(None),
                        )
                        .distinct()
                        .order_by(DOCUMENTS.c.source_scope_id)
                        .limit(PUBLISHED_SCOPE_LIMIT + 1)
                    )
                )
                .scalars()
                .all()
            )
        if len(values) > PUBLISHED_SCOPE_LIMIT:
            raise HarborConflictError("published source enumeration exceeds the configured budget")
        return tuple(str(value) for value in values)

    async def authorized_document_ids(
        self, tenant_id: str, document_ids: tuple[str, ...], *, access: AccessContext | None
    ) -> set[str]:
        """Return the documents of ``document_ids`` that ``access`` may read."""
        if not document_ids:
            return set()
        async with self._client.sessions() as session:
            rows = (
                (
                    await session.execute(
                        authorized_documents(tenant_id, access).where(
                            DOCUMENTS.c.document_id.in_(document_ids),
                        )
                    )
                )
                .mappings()
                .all()
            )
        return {str(row["document_id"]) for row in rows}

    async def authorized_source_scope_ids(
        self,
        tenant_id: str,
        source_scope_ids: tuple[str, ...],
        *,
        access: AccessContext | None,
    ) -> set[str]:
        """Return source scopes with a current readable source permission snapshot."""
        if not source_scope_ids or access is None:
            return set()
        if str(access.tenant_id) != tenant_id:
            return set()
        source = PERMISSION_SNAPSHOTS.alias("requested_source_acl")
        async with self._client.sessions() as session:
            rows = (
                (
                    await session.execute(
                        select(source.c.resource_id).where(
                            source.c.tenant_id == tenant_id,
                            source.c.resource_kind == "source",
                            source.c.resource_id.in_(source_scope_ids),
                            readable_snapshot(source, access),
                        )
                    )
                )
                .scalars()
                .all()
            )
        return {str(value) for value in rows}
