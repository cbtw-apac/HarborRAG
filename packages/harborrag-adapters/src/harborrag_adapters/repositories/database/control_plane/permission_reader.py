"""PermissionReader over the access tables and ``documents``, for the read-only search login.

Each lookup runs one SQL statement on an autocommit connection that is never pinged,
under one deadline that covers the pool wait, the connect and the query. On PostgreSQL a
lookup's SQL text is the same at every list size, so each pooled connection prepares it
once and later lookups are one network round trip. Build the engine with
``create_access_engine``. Every failure, a malformed stored row included, becomes
``HarborAuthorizationUnavailableError`` with a fixed message: nothing partial is returned,
and neither the DSN nor a bound value reaches the caller. The reader only reads; the
access rules in core decide. Read only the columns migration 0053 grants the search login.

Typical usage example:

    engine = create_access_engine(dsn, lookup_timeout=timedelta(seconds=2))
    reader = SqlPermissionReader(engine, timeout=timedelta(seconds=2))
    loaded = await reader.load_key(key_id)
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from datetime import timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Any, assert_never

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import QueryableAttribute, aliased

from harborrag_adapters.repositories.database.ingestion_control.schema import DOCUMENTS
from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.domain.validation import require_tenant_id
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ports.access import LoadedKey
from harborrag_core.schemas.ids import (
    ApiKeyId,
    DocumentId,
    DocumentVersionId,
    GrantId,
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
    UserId,
)
from harborrag_core.security.access_rules import DocumentFacts, LocatedResources, Narrowing
from harborrag_core.security.grants import Caller, CallerKind, Grant, GrantRole, ResourceRef

from .engine import create_control_plane_engine
from .schemas import ProjectRow, SourceRow
from .schemas_access import (
    AclApiKeyRow,
    AclGrantRow,
    AclGroupMembershipRow,
    AclGroupRow,
    TenantRow,
)

UNAVAILABLE_MESSAGE = "permission store unavailable"
ACCESS_POOL_SIZE = 5
ACCESS_MAX_OVERFLOW = 8
DOCUMENT_CHECK_CONNECTIONS = 6
"""Most connections ``document_facts`` holds at once.

One pool serves the checks that let a request in and the check of what a search found. The
connections left over are for the first, so searches that wait on a slow store cannot make
every other caller's request fail.
"""
ACCESS_POOL_RECYCLE_SECONDS = 1800
"""Age in seconds after which a pooled access connection is replaced at its next checkout.

It bounds how long a connection can sit in the pool, so a failover or an idle-connection
drop leaves fewer stale connections to fail a lookup each. Replacing one costs a connect,
never a round trip on the lookups in between, which a ping on every checkout would.
"""
FORCE_CLOSE_GRACE = timedelta(seconds=0.5)
"""Longest wait for an abandoned lookup to end after its cancel before it is force-closed.

A healthy PostgreSQL answers asyncpg's cancel request in one new connection and one round
trip, a few milliseconds locally and well under this across regions, TLS included. The
reader uses the lookup timeout instead when that is shorter, so a silent peer holds a
pool slot for at most twice the lookup timeout.
"""

_ANY_CONNECTION = nullcontext()
"""The place of a lookup that may use every pooled connection."""

_Rows = Sequence[sa.Row[Any]]
_IdColumn = sa.ColumnElement[str] | QueryableAttribute[str]
_IdsMatch = Callable[[_IdColumn, Collection[str]], sa.ColumnElement[bool]]
"""Builds the condition that ``column`` is one of ``ids``."""

_GRANT_COLUMNS = (
    AclGrantRow.grant_id,
    AclGrantRow.tenant_id.label("grant_tenant_id"),
    AclGrantRow.project_id.label("grant_project_id"),
    AclGrantRow.source_id.label("grant_source_id"),
    AclGrantRow.all_tenants,
    AclGrantRow.role,
)
"""The grant columns every grant-reading statement selects, folded by ``_grant``."""


class _Located(StrEnum):
    """Which branch of the ``locate`` statement produced a row."""

    TENANT = "tenant"
    PROJECT = "project"
    SOURCE = "source"


def create_access_engine(dsn: str, *, lookup_timeout: timedelta) -> AsyncEngine:
    """Create the engine the permission lookups run on.

    Connections run in autocommit, so no BEGIN or ROLLBACK surrounds a lookup. On
    PostgreSQL each new session gets ``statement_timeout`` equal to ``lookup_timeout``,
    is read-only by default and has ``search_path`` set to ``public``, all set once per
    connection rather than per lookup. The fixed ``search_path`` outranks the login's
    own setting, so the login cannot put tables of its own before the access tables.
    Checkouts are not pinged: a stale pooled connection fails one lookup as unavailable,
    which fails closed. A pooled connection older than ``ACCESS_POOL_RECYCLE_SECONDS`` is
    replaced at its next checkout.

    Args:
        dsn: Database URL of the read-only login; may hold its password.
        lookup_timeout: Longest one lookup may take; PostgreSQL rounds it up to whole
            milliseconds.

    Returns:
        A pooled engine on PostgreSQL, the control plane's SQLite engine otherwise.
    """
    connect_args: dict[str, Any] = {}
    if sa.make_url(dsn).get_backend_name() == "postgresql":
        milliseconds = max(1, math.ceil(lookup_timeout.total_seconds() * 1000))
        connect_args["server_settings"] = {
            "statement_timeout": str(milliseconds),
            "default_transaction_read_only": "on",
            "search_path": "public",
        }
    engine = create_control_plane_engine(
        dsn,
        pool_size=ACCESS_POOL_SIZE,
        max_overflow=ACCESS_MAX_OVERFLOW,
        pool_recycle=ACCESS_POOL_RECYCLE_SECONDS,
        connect_args=connect_args,
    )
    return engine.execution_options(isolation_level="AUTOCOMMIT")


class SqlPermissionReader:
    """PermissionReader that reads the control-plane database through one engine.

    Each method runs exactly one statement, ``document_facts`` with no IDs none. On
    PostgreSQL that is one round trip once the pooled connection has prepared it; its
    first use on a connection adds one prepare. Grants come back ordered by grant ID.
    ``document_facts`` lookups share ``DOCUMENT_CHECK_CONNECTIONS`` of the pool and wait
    for one within their deadline; the other lookups may use every connection.

    Args:
        engine: Engine on the read-only login, from ``create_access_engine``.
        timeout: Longest one lookup may take, pool wait and connect included.
    """

    def __init__(self, engine: AsyncEngine, *, timeout: timedelta) -> None:
        self._engine = engine
        self._timeout = timeout
        self._force_close_grace = min(FORCE_CLOSE_GRACE, timeout).total_seconds()
        self._ids_match: _IdsMatch = _any_of if engine.dialect.name == "postgresql" else _in_list
        self._document_checks = asyncio.Semaphore(DOCUMENT_CHECK_CONNECTIONS)
        self._abandoned: set[asyncio.Task[_Rows]] = set()

    async def load_key(self, key_id: ApiKeyId) -> LoadedKey | None:
        """Load a key, its owner's groups and their grants in one SELECT.

        Returns ``None`` when no key has this ID or a service key's group row is gone.
        """
        return await self._read(_key_statement(key_id), _loaded_key)

    async def caller_grants(self, caller: Caller) -> tuple[frozenset[GroupId], tuple[Grant, ...]]:
        """Return the caller's groups in its own tenant and their grants."""
        return await self._read(_caller_statement(caller), _groups_and_grants)

    async def locate(self, tenant_id: TenantId, narrowing: Narrowing) -> LocatedResources:
        """Find the named projects and sources in any tenant, and whether ``tenant_id`` exists."""
        return await self._read(_locate_statement(tenant_id, narrowing, self._ids_match), _located)

    async def document_facts(
        self, document_ids: Collection[DocumentId]
    ) -> Mapping[DocumentId, DocumentFacts]:
        """Return the labels and ACTIVE version of each known, fully labelled document."""
        if not document_ids:
            return MappingProxyType({})
        statement = _facts_statement(document_ids, self._ids_match)
        return await self._read(statement, _facts, place=self._document_checks)

    async def aclose(self) -> None:
        """Force-close the lookups still abandoned and wait for them to end.

        Call it before disposing of the engine, which does not close a connection that
        is still checked out. The wait is at most the force-close grace.
        """
        abandoned = tuple(self._abandoned)
        if not abandoned:
            return
        for fetch in abandoned:
            fetch.cancel()
        await asyncio.wait(abandoned, timeout=self._force_close_grace)

    async def _read[T](
        self,
        statement: sa.Executable,
        fold: Callable[[_Rows], T],
        *,
        place: AbstractAsyncContextManager[None] = _ANY_CONNECTION,
    ) -> T:
        """Run one statement under the deadline and fold its rows, or fail as unavailable.

        The statement runs in its own task, awaited through ``asyncio.shield``. At the
        deadline the lookup stops waiting at once and cancels the task without awaiting
        it, because cancelling a query on a silent peer can block without bound inside
        asyncpg. A healthy store answers the cancel and the connection closes cleanly. A
        fetch still running after a short grace is cancelled again, which makes SQLAlchemy
        force-close the connection and frees its pool slot instead of holding it until the
        peer closes. A force-closed connection fails the next lookup that checks it out,
        which then reconnects. The task holds ``place``, one of a share of the pool, for
        as long as it holds its connection.
        """
        with _unavailable_on_failure():
            fetch = asyncio.create_task(self._fetch(statement, place))
            try:
                async with asyncio.timeout(self._timeout.total_seconds()):
                    rows = await asyncio.shield(fetch)
            except BaseException:
                self._abandon(fetch)
                raise
            return fold(rows)

    async def _fetch(
        self, statement: sa.Executable, place: AbstractAsyncContextManager[None]
    ) -> _Rows:
        """Check out a connection in ``place``, run the statement and return all its rows."""
        async with place, self._engine.connect() as connection:
            return (await connection.execute(statement)).all()

    def _abandon(self, fetch: asyncio.Task[_Rows]) -> None:
        """Cancel an unfinished fetch, force it if it lingers, and hold it until it ends.

        The first cancel stops the query, and SQLAlchemy then invalidates the connection
        with a graceful close that waits for asyncpg's cancel request. A healthy store
        answers that within milliseconds, so the fetch ends and its connection closes
        cleanly. If the fetch is still running after ``_force_close_grace`` seconds, a
        second cancel interrupts the wait and SQLAlchemy force-closes the connection.
        Nobody awaits the fetch's outcome.
        """
        if fetch.done():
            return
        fetch.cancel()
        self._abandoned.add(fetch)
        fetch.add_done_callback(self._forget)
        force_close = asyncio.get_running_loop().call_later(self._force_close_grace, fetch.cancel)
        fetch.add_done_callback(lambda _: force_close.cancel())

    def _forget(self, fetch: asyncio.Task[_Rows]) -> None:
        """Drop an abandoned fetch once it ends, consuming its outcome."""
        self._abandoned.discard(fetch)
        if not fetch.cancelled():
            fetch.exception()


@contextmanager
def _unavailable_on_failure() -> Generator[None]:
    """Turn any failure to reach, query or read the store into the one unavailable error."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - a refused connect is a raw OSError and a bad row a ValueError; each means the decision cannot be read
        raise HarborAuthorizationUnavailableError(UNAVAILABLE_MESSAGE) from exc


def _key_statement(key_id: ApiKeyId) -> sa.Select[Any]:
    """Select the key with one row per grant of each group its owner belongs to.

    A service key's group is its owner group; a personal key's groups are the user's
    memberships in the key's tenant.
    """
    owner_group = aliased(AclGroupRow, name="owner_group")
    caller_group_id = sa.func.coalesce(owner_group.group_id, AclGroupMembershipRow.group_id)
    return (
        sa.select(
            AclApiKeyRow.key_id,
            AclApiKeyRow.secret_hash,
            AclApiKeyRow.environment,
            AclApiKeyRow.tenant_id.label("key_tenant_id"),
            AclApiKeyRow.user_id.label("key_user_id"),
            AclApiKeyRow.group_id.label("key_group_id"),
            AclApiKeyRow.expires_at,
            AclApiKeyRow.revoked_at,
            AclApiKeyRow.legacy_owner,
            owner_group.group_id.label("owner_group_id"),
            caller_group_id.label("group_id"),
            *_GRANT_COLUMNS,
        )
        .select_from(AclApiKeyRow)
        .outerjoin(
            owner_group,
            sa.and_(
                owner_group.group_id == AclApiKeyRow.group_id,
                owner_group.tenant_id == AclApiKeyRow.tenant_id,
            ),
        )
        .outerjoin(
            AclGroupMembershipRow,
            sa.and_(
                AclGroupMembershipRow.user_id == AclApiKeyRow.user_id,
                AclGroupMembershipRow.tenant_id == AclApiKeyRow.tenant_id,
            ),
        )
        .outerjoin(AclGrantRow, AclGrantRow.group_id == caller_group_id)
        .where(AclApiKeyRow.key_id == key_id)
        .order_by(AclGrantRow.grant_id)
    )


def _caller_statement(caller: Caller) -> sa.Select[Any]:
    """Select the caller's groups in its tenant, one row per grant of each group."""
    match caller.kind:
        case CallerKind.SERVICE:
            group_id = AclGroupRow.group_id
            groups = (
                sa.select(group_id.label("group_id"), *_GRANT_COLUMNS)
                .select_from(AclGroupRow)
                .where(group_id == caller.id, AclGroupRow.tenant_id == caller.tenant_id)
            )
        case CallerKind.USER:
            group_id = AclGroupMembershipRow.group_id
            groups = (
                sa.select(group_id.label("group_id"), *_GRANT_COLUMNS)
                .select_from(AclGroupMembershipRow)
                .where(
                    AclGroupMembershipRow.user_id == caller.id,
                    AclGroupMembershipRow.tenant_id == caller.tenant_id,
                )
            )
        case _:
            assert_never(caller.kind)
    return groups.outerjoin(AclGrantRow, AclGrantRow.group_id == group_id).order_by(
        AclGrantRow.grant_id
    )


def _locate_statement(
    tenant_id: TenantId, narrowing: Narrowing, ids_match: _IdsMatch
) -> sa.CompoundSelect:
    """Select the request tenant if it exists, plus every named project and source.

    Only the tenant branch reads ``tenant_id``; the named items are found in any tenant.
    """
    no_project = sa.cast(sa.null(), sa.Text)
    tenant_exists = sa.or_(
        sa.select(TenantRow.tenant_id).where(TenantRow.tenant_id == tenant_id).exists(),
        sa.select(ProjectRow.tenant_id).where(ProjectRow.tenant_id == tenant_id).exists(),
    )
    tenant = sa.select(
        _kind(_Located.TENANT),
        sa.literal(tenant_id, sa.Text).label("item_id"),
        sa.literal(tenant_id, sa.Text).label("tenant_id"),
        no_project.label("project_id"),
    ).where(tenant_exists)
    projects = sa.select(
        _kind(_Located.PROJECT), ProjectRow.id, ProjectRow.tenant_id, no_project
    ).where(ids_match(ProjectRow.id, narrowing.project_ids))
    sources = sa.select(
        _kind(_Located.SOURCE), SourceRow.id, SourceRow.tenant_id, SourceRow.project_id
    ).where(ids_match(SourceRow.id, narrowing.source_ids))
    return sa.union_all(tenant, projects, sources)


def _any_of(column: _IdColumn, ids: Collection[str]) -> sa.ColumnElement[bool]:
    """Match ``column`` against one array parameter: one SQL text for every list size."""
    return column == sa.any_(sa.bindparam(None, list(ids), type_=postgresql.ARRAY(sa.String())))


def _in_list(column: _IdColumn, ids: Collection[str]) -> sa.ColumnElement[bool]:
    """Match ``column`` against an expanded IN list, for SQLite, which has no arrays."""
    return column.in_(list(ids))


def _kind(kind: _Located) -> sa.Label[str]:
    """Label a ``locate`` row with the branch that produced it."""
    return sa.literal(kind.value, sa.Text).label("kind")


def _facts_statement(document_ids: Collection[DocumentId], ids_match: _IdsMatch) -> sa.Select[Any]:
    """Select the labels and ACTIVE version of the fully labelled documents named."""
    return sa.select(
        DOCUMENTS.c.document_id,
        DOCUMENTS.c.tenant_id,
        DOCUMENTS.c.project_id,
        DOCUMENTS.c.source_id,
        DOCUMENTS.c.active_document_version_id,
    ).where(
        ids_match(DOCUMENTS.c.document_id, document_ids),
        DOCUMENTS.c.project_id.is_not(None),
        DOCUMENTS.c.source_id.is_not(None),
    )


def _loaded_key(rows: _Rows) -> LoadedKey | None:
    """Fold the key rows into a key, or ``None`` for no key or a missing owner group."""
    if not rows:
        return None
    key = rows[0]
    if key.key_group_id is not None and key.owner_group_id is None:
        return None
    group_ids, grants = _groups_and_grants(rows)
    return LoadedKey(
        key_id=ApiKeyId(key.key_id),
        secret_hash=key.secret_hash,
        environment=key.environment,
        caller=_caller(key),
        expires_at=key.expires_at,
        revoked_at=key.revoked_at,
        group_ids=group_ids,
        grants=grants,
        legacy_owner=key.legacy_owner,
    )


def _caller(key: sa.Row[Any]) -> Caller:
    """Return the user or service group a key row acts for.

    A key without an owner, or of a tenant ID that only an earlier release accepted, raises
    ``ValueError``.
    """
    require_tenant_id(key.key_tenant_id)
    tenant_id = TenantId(key.key_tenant_id)
    if key.key_user_id is not None:
        return Caller(CallerKind.USER, UserId(key.key_user_id), tenant_id)
    if key.key_group_id is not None:
        return Caller(CallerKind.SERVICE, GroupId(key.key_group_id), tenant_id)
    raise ValueError("stored key has no owner")


def _groups_and_grants(rows: _Rows) -> tuple[frozenset[GroupId], tuple[Grant, ...]]:
    """Fold group and grant rows, one grant per ID, in row order."""
    group_ids = frozenset(GroupId(row.group_id) for row in rows if row.group_id is not None)
    grants = {row.grant_id: _grant(row) for row in rows if row.grant_id is not None}
    return group_ids, tuple(grants.values())


def _grant(row: sa.Row[Any]) -> Grant:
    """Build one grant; a stored role or target outside the rules raises ``ValueError``."""
    target = ResourceRef(
        TenantId(row.grant_tenant_id),
        None if row.grant_project_id is None else ProjectId(row.grant_project_id),
        None if row.grant_source_id is None else SourceId(row.grant_source_id),
        all_tenants=bool(row.all_tenants),
    )
    return Grant(GrantId(row.grant_id), GroupId(row.group_id), target, GrantRole(row.role))


def _located(rows: _Rows) -> LocatedResources:
    """Fold ``locate`` rows into read-only mappings and the tenant's existence."""
    projects: dict[ProjectId, TenantId] = {}
    sources: dict[SourceId, ResourceRef] = {}
    tenant_exists = False
    for row in rows:
        kind = _Located(row.kind)
        match kind:
            case _Located.TENANT:
                tenant_exists = True
            case _Located.PROJECT:
                projects[ProjectId(row.item_id)] = TenantId(row.tenant_id)
            case _Located.SOURCE:
                sources[SourceId(row.item_id)] = ResourceRef(
                    TenantId(row.tenant_id), ProjectId(row.project_id), SourceId(row.item_id)
                )
            case _:
                assert_never(kind)
    return LocatedResources(
        projects=MappingProxyType(projects),
        sources=MappingProxyType(sources),
        tenant_exists=tenant_exists,
    )


def _facts(rows: _Rows) -> Mapping[DocumentId, DocumentFacts]:
    """Fold document rows into a read-only mapping of facts by document ID."""
    facts = {
        DocumentId(row.document_id): DocumentFacts(
            DocumentId(row.document_id),
            SourceLabels(row.tenant_id, row.project_id, row.source_id),
            None
            if row.active_document_version_id is None
            else DocumentVersionId(row.active_document_version_id),
        )
        for row in rows
    }
    return MappingProxyType(facts)
