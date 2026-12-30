"""AccessAdminStore over the access tables, for the owner login.

Each ``apply`` runs in one session transaction: it locks the change's tenant, checks the
actor's key and grants and the change's references, writes the change, then adds its one
audit row, and any refusal rolls every write back. The lock comes first, so the checks of
one change see every earlier change of the tenant. On PostgreSQL every transaction, reads
included, starts with a lock wait and a statement deadline, so no call waits without bound
on a row another change holds. No message and no chained traceback carries a bound
value: an ``IntegrityError`` that gets past the checks, as in a race, becomes
``UnknownReferenceError`` ``from None``, with no field. Each listing is one SELECT
keyed by ID. On PostgreSQL the IDs compare under ``COLLATE "C"``, so pages follow the same
code-point order as SQLite and the in-memory store.

Typical usage example:

    store = SqlAccessAdminStore(create_session_factory(owner_engine))
    await store.apply(NewGroup(tenant_id, new_group_id(), "Support"), actor=actor, at=now)
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Generator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, NamedTuple, assert_never

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import Insert as PostgresInsert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import Insert as SqliteInsert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from harborrag_adapters.repositories.backends.sqlalchemy import UTCDateTime
from harborrag_core.contracts.errors import (
    AccessChangeNotAppliedError,
    HarborAlreadyExistsError,
    HarborAuthorizationUnavailableError,
    HarborError,
    HarborInUseError,
    HarborNotFoundError,
    UnknownReferenceError,
)
from harborrag_core.domain.project_removal import is_deleting
from harborrag_core.schemas.ids import (
    ApiKeyId,
    GrantId,
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
    UserId,
)
from harborrag_core.security.access_admin import (
    LAST_ADMIN_MESSAGE,
    SHORTEST_KEY_LIFE,
    AccessChange,
    AdminPage,
    AuditActor,
    GrantRevocation,
    GroupDeletion,
    GroupRecord,
    KeyIssue,
    KeyRecord,
    KeyRevocation,
    KeyRotation,
    MembershipRemoval,
    NewGrant,
    NewGroup,
    NewMembership,
    NewUser,
    TenantBootstrap,
    UserRecord,
    require_current_admin,
    require_reach,
    tenant_of,
)
from harborrag_core.security.grants import Caller, CallerKind, Grant, GrantRole, ResourceRef

from .access_admin_audit import audit_row
from .mapping import job_to_domain, project_to_domain
from .permission_reader import (
    _caller_statement,
    _groups_and_grants,
    _key_statement,
    _loaded_key,
)
from .schemas import Base, JobRow, ProjectRow, SourceRow
from .schemas_access import (
    AclApiKeyRow,
    AclAuditLogRow,
    AclGrantRow,
    AclGroupMembershipRow,
    AclGroupRow,
    AclUserRow,
    TenantRow,
)
from .tenant_lock import lock_tenant

UNAVAILABLE_MESSAGE = "access store unavailable"
RACE_MESSAGE = "the change names a missing or mismatched reference"
NOT_FOUND_MESSAGE = "not found"
ALREADY_EXISTS_MESSAGE = "already exists"
_BYTE_ORDER_COLLATION = "C"
_POSTGRESQL = "postgresql"
_SQLITE = "sqlite"
_LOCK_TIMEOUT = sa.text("SET LOCAL lock_timeout = '2s'")
"""How long a statement waits for a lock: the access lookup's default deadline, 2 s.

A change that meets a row another change holds, such as a second bootstrap of one tenant,
fails as unavailable no later than a permission lookup would.
"""
_STATEMENT_TIMEOUT = sa.text("SET LOCAL statement_timeout = '5s'")
"""Longest one statement may run, lock wait included.

Longer than the lock wait, so a held lock fails on the lock wait first. Each statement
touches a few rows by key, so this only cuts one that is stuck for another reason.
"""

_IdColumn = sa.ColumnElement[str] | InstrumentedAttribute[str]

_USER_COLUMNS = (
    AclUserRow.user_id,
    AclUserRow.tenant_id,
    AclUserRow.email,
    AclUserRow.display_name,
)
_GROUP_COLUMNS = (AclGroupRow.group_id, AclGroupRow.tenant_id, AclGroupRow.name)
_GRANT_COLUMNS = (
    AclGrantRow.grant_id,
    AclGrantRow.group_id,
    AclGrantRow.tenant_id,
    AclGrantRow.project_id,
    AclGrantRow.source_id,
    AclGrantRow.all_tenants,
    AclGrantRow.role,
)
_KEY_COLUMNS = (
    AclApiKeyRow.key_id,
    AclApiKeyRow.tenant_id,
    AclApiKeyRow.user_id,
    AclApiKeyRow.group_id,
    AclApiKeyRow.name,
    AclApiKeyRow.environment,
    AclApiKeyRow.created_at,
    AclApiKeyRow.expires_at,
    AclApiKeyRow.revoked_at,
    AclApiKeyRow.legacy_owner,
)
"""Every key column but the secret hash and the revocation reason, which no read returns."""
_TENANT_ADMIN_GRANT = (
    AclGrantRow.role == GrantRole.ADMIN.value,
    AclGrantRow.project_id.is_(None),
    AclGrantRow.source_id.is_(None),
)
"""Conditions of a grant that is ADMIN on its whole tenant, with no project and no source."""
_WAS_TENANT_ADMIN = "was_tenant_admin"
"""Label of the revoked grant's ``_TENANT_ADMIN_GRANT`` value in the revocation's RETURNING."""


@contextmanager
def _store_errors() -> Generator[None]:
    """Turn database failures into the port's errors; the store's own refusals pass through.

    The engine's message for a refused row can quote the row, so the race error is raised
    ``from None``. It names no field, because the store cannot tell which reference or
    database check refused the row. Any other failure means the store cannot be read or
    written. It keeps its cause for the operator's traceback; the control-plane engine
    hides bound values.
    """
    try:
        yield
    except HarborError:
        raise
    except IntegrityError:
        raise UnknownReferenceError(RACE_MESSAGE) from None
    except Exception as exc:  # noqa: BLE001 - asyncpg raises a rejected login outside SQLAlchemy, and a bad stored row raises ValueError; each means the store cannot be read
        raise HarborAuthorizationUnavailableError(UNAVAILABLE_MESSAGE) from exc


@dataclass(slots=True)
class SqlAccessAdminStore:
    """AccessAdminStore over the control-plane database, through the owner login.

    ``apply`` checks before it writes, in the order the in-memory store does, so both
    report the same error for the same change. Changes of one tenant take turns on its
    ``tenants`` row: see ``lock_tenant``, and a bootstrap, which may create the row, locks
    it with ``FOR UPDATE``. A member removal and a grant revocation check under that lock
    that they did not take the tenant's last admins away, so two such changes that each cut
    one of the last two admins cannot both pass. On PostgreSQL a group deletion also locks
    the group row with ``FOR UPDATE`` before it counts what still uses it. On PostgreSQL a
    statement waits at most 2 s for a lock and runs at most 5 s, then a change fails with
    ``AccessChangeNotAppliedError`` and writes nothing.

    Attributes:
        sessions: Session factory on the owner login, from ``create_session_factory``.
    """

    sessions: async_sessionmaker[AsyncSession]

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        """Open a session transaction, bounded by the lock and statement deadlines on PostgreSQL.

        ``SET LOCAL`` lasts until the transaction ends, so the deadlines never outlive it
        on a pooled connection.
        """
        async with self.sessions.begin() as session:
            if session.get_bind().dialect.name == _POSTGRESQL:
                await session.execute(_LOCK_TIMEOUT)
                await session.execute(_STATEMENT_TIMEOUT)
            yield session

    async def apply(self, change: AccessChange, *, actor: AuditActor, at: datetime) -> bool:
        """Apply one change and its audit row in one transaction."""
        committing = False
        try:
            with _store_errors():
                async with self._transaction() as session:
                    applied = await _ChangeWriter(session, actor, at).apply(change)
                    committing = True
        except HarborAuthorizationUnavailableError as error:
            if committing:
                raise
            raise AccessChangeNotAppliedError(UNAVAILABLE_MESSAGE) from error.__cause__
        return applied

    async def find_grant(self, tenant_id: TenantId, grant_id: GrantId) -> Grant | None:
        """Return the tenant's grant with this ID, or ``None``."""
        statement = sa.select(*_GRANT_COLUMNS).where(
            AclGrantRow.grant_id == grant_id, AclGrantRow.tenant_id == tenant_id
        )
        with _store_errors():
            async with self._transaction() as session:
                row = (await session.execute(statement)).one_or_none()
        return None if row is None else _grant(row)

    async def find_key(self, tenant_id: TenantId, key_id: ApiKeyId) -> KeyRecord | None:
        """Return the tenant's key with this ID, without its secret, or ``None``."""
        statement = sa.select(*_KEY_COLUMNS).where(
            AclApiKeyRow.key_id == key_id, AclApiKeyRow.tenant_id == tenant_id
        )
        with _store_errors():
            async with self._transaction() as session:
                row = (await session.execute(statement)).one_or_none()
        return None if row is None else _key_record(row)

    async def has_user(self, tenant_id: TenantId, user_id: UserId) -> bool:
        """Tell whether the tenant has this user."""
        statement = sa.select(AclUserRow.user_id).where(
            AclUserRow.user_id == user_id, AclUserRow.tenant_id == tenant_id
        )
        with _store_errors():
            async with self._transaction() as session:
                return await session.scalar(statement) is not None

    async def find_user_by_email(self, tenant_id: TenantId, email: str) -> UserRecord | None:
        """Return the tenant's user whose email, lowercased, is ``email``, or ``None``."""
        statement = sa.select(*_USER_COLUMNS).where(
            AclUserRow.tenant_id == tenant_id, sa.func.lower(AclUserRow.email) == email
        )
        with _store_errors():
            async with self._transaction() as session:
                row = (await session.execute(statement)).one_or_none()
        return None if row is None else _user_record(row)

    async def list_users(
        self, tenant_id: TenantId, *, limit: int, after: str | None
    ) -> AdminPage[UserRecord]:
        """List the tenant's users by ID."""
        statement = sa.select(*_USER_COLUMNS).where(AclUserRow.tenant_id == tenant_id)
        with _store_errors():
            async with self._transaction() as session:
                return await _read_page(
                    session, statement, AclUserRow.user_id, _user_record, _Window(limit, after)
                )

    async def list_groups(
        self, tenant_id: TenantId, *, limit: int, after: str | None
    ) -> AdminPage[GroupRecord]:
        """List the tenant's groups by ID."""
        statement = sa.select(*_GROUP_COLUMNS).where(AclGroupRow.tenant_id == tenant_id)
        with _store_errors():
            async with self._transaction() as session:
                return await _read_page(
                    session, statement, AclGroupRow.group_id, _group_record, _Window(limit, after)
                )

    async def list_members(
        self, tenant_id: TenantId, group_id: GroupId, *, limit: int, after: str | None
    ) -> AdminPage[UserRecord]:
        """List a group's users by user ID, after checking the group in the same transaction."""
        group = sa.select(AclGroupRow.group_id).where(
            AclGroupRow.group_id == group_id, AclGroupRow.tenant_id == tenant_id
        )
        members = (
            sa.select(*_USER_COLUMNS)
            .join(
                AclGroupMembershipRow,
                sa.and_(
                    AclGroupMembershipRow.user_id == AclUserRow.user_id,
                    AclGroupMembershipRow.tenant_id == AclUserRow.tenant_id,
                ),
            )
            .where(
                AclGroupMembershipRow.group_id == group_id,
                AclGroupMembershipRow.tenant_id == tenant_id,
            )
        )
        with _store_errors():
            async with self._transaction() as session:
                if await session.scalar(group) is None:
                    raise HarborNotFoundError(NOT_FOUND_MESSAGE)
                return await _read_page(
                    session, members, AclUserRow.user_id, _user_record, _Window(limit, after)
                )

    async def list_grants(
        self, tenant_id: TenantId, *, group_id: GroupId | None, limit: int, after: str | None
    ) -> AdminPage[Grant]:
        """List the tenant's grants by grant ID, only one group's when ``group_id`` is set."""
        statement = sa.select(*_GRANT_COLUMNS).where(AclGrantRow.tenant_id == tenant_id)
        if group_id is not None:
            statement = statement.where(AclGrantRow.group_id == group_id)
        with _store_errors():
            async with self._transaction() as session:
                return await _read_page(
                    session, statement, AclGrantRow.grant_id, _grant, _Window(limit, after)
                )

    async def list_keys(
        self, tenant_id: TenantId, *, limit: int, after: str | None
    ) -> AdminPage[KeyRecord]:
        """List the tenant's keys by key ID, without secrets."""
        statement = sa.select(*_KEY_COLUMNS).where(AclApiKeyRow.tenant_id == tenant_id)
        with _store_errors():
            async with self._transaction() as session:
                return await _read_page(
                    session, statement, AclApiKeyRow.key_id, _key_record, _Window(limit, after)
                )

    async def grants_naming(
        self, tenant_id: TenantId, *, project_id: ProjectId, source_id: SourceId | None = None
    ) -> tuple[GrantId, ...]:
        """List the tenant's grants on the source, or on the project and its sources, by ID."""
        statement = sa.select(AclGrantRow.grant_id).where(
            AclGrantRow.tenant_id == tenant_id, AclGrantRow.project_id == project_id
        )
        if source_id is not None:
            statement = statement.where(AclGrantRow.source_id == source_id)
        with _store_errors():
            async with self._transaction() as session:
                return tuple(
                    GrantId(grant_id) for grant_id in sorted(await session.scalars(statement))
                )


@dataclass(frozen=True, slots=True)
class _ChangeWriter:
    """Checks and writes one change, then its audit row, inside an open transaction.

    Attributes:
        session: Session whose transaction the caller commits or rolls back.
        actor: Who makes the change; also stored as ``created_by`` and ``revoked_by``.
        at: When the change happens.
    """

    session: AsyncSession
    actor: AuditActor
    at: datetime

    async def apply(self, change: AccessChange) -> bool:
        """Lock the tenant and re-check the actor, but for a bootstrap, then dispatch by kind."""
        if isinstance(change, TenantBootstrap):
            await self._bootstrap(change)
            return True
        started = monotonic()
        if not await lock_tenant(self.session, tenant_of(change)):
            raise _unknown("tenant not found", "tenant_id")
        await self._check_actor(change, self.at + timedelta(seconds=monotonic() - started))
        match change:
            case NewUser() | NewGroup() | NewMembership() | MembershipRemoval() | GroupDeletion():
                await self._apply_people(change)
            case NewGrant() | GrantRevocation():
                await self._apply_grant(change)
            case KeyIssue() | KeyRevocation() | KeyRotation():
                return await self._apply_key(change)
            case _:
                assert_never(change)
        return True

    async def _apply_people(
        self, change: NewUser | NewGroup | NewMembership | MembershipRemoval | GroupDeletion
    ) -> None:
        match change:
            case NewUser():
                await self._insert_user(change)
            case NewGroup():
                await self._insert_group(change)
            case NewMembership():
                await self._check_group(change.tenant_id, change.group_id)
                await self._check_user(change.tenant_id, change.user_id)
                await self._insert_membership(change.tenant_id, change.group_id, change.user_id)
            case MembershipRemoval():
                await self._remove_member(change)
            case GroupDeletion():
                await self._delete_group(change)
            case _:
                assert_never(change)
        await self._audit(change)

    async def _apply_grant(self, change: NewGrant | GrantRevocation) -> None:
        match change:
            case NewGrant():
                await self._check_grant_target(change.grant)
                await self._insert_grant(change.grant)
                await self._audit(change)
            case GrantRevocation():
                await self._revoke_grant(change)
            case _:
                assert_never(change)

    async def _apply_key(self, change: KeyIssue | KeyRevocation | KeyRotation) -> bool:
        match change:
            case KeyIssue():
                await self._check_owner(change.owner)
                await self._insert_key(change)
                await self._audit(change)
            case KeyRevocation():
                return await self._revoke_key(change)
            case KeyRotation():
                await self._shorten_old_key(change)
                await self._check_owner(change.new_key.owner)
                await self._insert_key(change.new_key)
                await self._audit(change)
            case _:
                assert_never(change)
        return True

    async def _bootstrap(self, change: TenantBootstrap) -> None:
        """Create the tenant row if missing, lock it, refuse a second admin, then write."""
        tenant_id = change.user.tenant_id
        await self.session.execute(
            self._insert_into(TenantRow)
            .values(tenant_id=tenant_id, created_at=self.at)
            .on_conflict_do_nothing()
        )
        await self.session.execute(
            sa.select(TenantRow.tenant_id).where(TenantRow.tenant_id == tenant_id).with_for_update()
        )
        admin_grants = await self._ids(
            sa.select(AclGrantRow.grant_id).where(
                AclGrantRow.tenant_id == tenant_id, *_TENANT_ADMIN_GRANT
            )
        )
        if admin_grants:
            raise HarborAlreadyExistsError(
                "tenant already bootstrapped", existing_id=admin_grants[0]
            )
        await self._insert_user(change.user)
        await self._insert_group(change.group)
        await self._insert_membership(tenant_id, change.group.group_id, change.user.user_id)
        await self._insert_grant(change.grant.grant)
        await self._insert_key(change.key)
        await self._audit(change)

    async def _remove_member(self, change: MembershipRemoval) -> None:
        """Delete the membership, then refuse if no tenant admin is left."""
        statement = (
            sa.delete(AclGroupMembershipRow)
            .where(
                AclGroupMembershipRow.group_id == change.group_id,
                AclGroupMembershipRow.user_id == change.user_id,
                AclGroupMembershipRow.tenant_id == change.tenant_id,
            )
            .returning(AclGroupMembershipRow.group_id)
            .execution_options(synchronize_session=False)
        )
        if (await self.session.execute(statement)).first() is None:
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        admin_group = sa.select(AclGrantRow.grant_id).where(
            AclGrantRow.group_id == change.group_id,
            AclGrantRow.tenant_id == change.tenant_id,
            *_TENANT_ADMIN_GRANT,
        )
        if await self._exists(admin_group) and not await self._has_tenant_admin(change.tenant_id):
            raise _last_admin(change.group_id, [change.user_id])

    async def _revoke_grant(self, change: GrantRevocation) -> None:
        """Delete the grant, then refuse if no tenant admin is left."""
        statement = (
            sa.delete(AclGrantRow)
            .where(
                AclGrantRow.grant_id == change.grant_id,
                AclGrantRow.tenant_id == change.tenant_id,
            )
            .returning(
                AclGrantRow.group_id,
                sa.and_(*_TENANT_ADMIN_GRANT).label(_WAS_TENANT_ADMIN),
            )
            .execution_options(synchronize_session=False)
        )
        revoked = (await self.session.execute(statement)).one_or_none()
        if revoked is None:
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        if revoked._mapping[_WAS_TENANT_ADMIN] and not await self._has_tenant_admin(
            change.tenant_id
        ):
            await self._refuse_if_members(revoked.group_id)
        await self._audit(change, held_by=revoked.group_id)

    async def _refuse_if_members(self, group_id: str) -> None:
        """Refuse a revocation that took the admin grant of a group with members.

        No tenant admin is left, so the group's members were the tenant's last admins. A
        group with no member made nobody an admin, so dropping its grant is allowed.
        """
        members = await self._ids(
            sa.select(AclGroupMembershipRow.user_id).where(
                AclGroupMembershipRow.group_id == group_id
            )
        )
        if members:
            raise _last_admin(group_id, members)

    async def _has_tenant_admin(self, tenant_id: TenantId) -> bool:
        """Tell whether a user of the tenant is in a group holding ADMIN on the whole tenant."""
        return await self._exists(
            sa.select(AclGroupMembershipRow.user_id)
            .join(
                AclGrantRow,
                sa.and_(
                    AclGrantRow.group_id == AclGroupMembershipRow.group_id,
                    AclGrantRow.tenant_id == AclGroupMembershipRow.tenant_id,
                ),
            )
            .where(AclGroupMembershipRow.tenant_id == tenant_id, *_TENANT_ADMIN_GRANT)
            .limit(1)
        )

    async def _delete_group(self, change: GroupDeletion) -> None:
        """Lock the group, list what still uses it, and delete it only when nothing does."""
        in_tenant = (
            AclGroupRow.group_id == change.group_id,
            AclGroupRow.tenant_id == change.tenant_id,
        )
        if not await self._exists(
            sa.select(AclGroupRow.group_id).where(*in_tenant).with_for_update()
        ):
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        group_id = change.group_id
        in_use = {
            "grant_ids": await self._ids(
                sa.select(AclGrantRow.grant_id).where(AclGrantRow.group_id == group_id)
            ),
            "member_user_ids": await self._ids(
                sa.select(AclGroupMembershipRow.user_id).where(
                    AclGroupMembershipRow.group_id == group_id
                )
            ),
            "key_ids": await self._ids(
                sa.select(AclApiKeyRow.key_id).where(AclApiKeyRow.group_id == group_id)
            ),
        }
        if any(in_use.values()):
            raise HarborInUseError("group is still in use", details=dict(in_use))
        await self.session.execute(
            sa.delete(AclGroupRow).where(*in_tenant).execution_options(synchronize_session=False)
        )

    async def _revoke_key(self, change: KeyRevocation) -> bool:
        """Revoke a live key; an already revoked one changes nothing and returns ``False``."""
        in_tenant = (
            AclApiKeyRow.key_id == change.key_id,
            AclApiKeyRow.tenant_id == change.tenant_id,
        )
        statement = (
            sa.update(AclApiKeyRow)
            .where(*in_tenant, AclApiKeyRow.revoked_at.is_(None))
            .values(
                revoked_at=self.at,
                revoked_by=self.actor.principal_id,
                revocation_reason=change.reason,
            )
            .returning(AclApiKeyRow.tenant_id, AclApiKeyRow.user_id, AclApiKeyRow.group_id)
            .execution_options(synchronize_session=False)
        )
        revoked = (await self.session.execute(statement)).one_or_none()
        if revoked is not None:
            await self._audit(change, held_by=_owner(revoked).principal_id)
            return True
        if await self._exists(sa.select(AclApiKeyRow.key_id).where(*in_tenant)):
            return False
        raise HarborNotFoundError(NOT_FOUND_MESSAGE)

    async def _shorten_old_key(self, change: KeyRotation) -> None:
        """End a live key at the earlier of its expiry and the grace end, or raise not found.

        The key must expire after it was created, so a grace that ends no later than that,
        as when this process's clock is behind the issuer's, ends just after it.
        """
        live = (
            AclApiKeyRow.key_id == change.old_key_id,
            AclApiKeyRow.tenant_id == change.tenant_id,
            AclApiKeyRow.revoked_at.is_(None),
            AclApiKeyRow.expires_at > self.at,
        )
        created_at = await self.session.scalar(sa.select(AclApiKeyRow.created_at).where(*live))
        if created_at is None:
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        ends_at = max(change.grace_ends_at, created_at + SHORTEST_KEY_LIFE)
        grace_ends_at = sa.literal(ends_at, UTCDateTime())
        statement = (
            sa.update(AclApiKeyRow)
            .where(*live)
            .values(
                expires_at=sa.case(
                    (AclApiKeyRow.expires_at < grace_ends_at, AclApiKeyRow.expires_at),
                    else_=grace_ends_at,
                )
            )
            .returning(AclApiKeyRow.key_id)
            .execution_options(synchronize_session=False)
        )
        if (await self.session.execute(statement)).first() is None:
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)

    async def _check_actor(self, change: AccessChange, now: datetime) -> None:
        """Refuse an actor without the key, admin grant or reach it needs now.

        Runs after the tenant lock, so it reads every change the tenant committed before.
        A system actor has no key and is not checked.
        """
        if self.actor.key_id is None:
            return
        rows = (await self.session.execute(_key_statement(self.actor.key_id))).all()
        target, principal = await self._named(change)
        actor_grants = require_current_admin(self.actor, _loaded_key(rows), target, now)
        if principal is not None:
            held = (await self.session.execute(_caller_statement(principal))).all()
            require_reach(actor_grants, _groups_and_grants(held)[1])

    async def _named(self, change: AccessChange) -> tuple[ResourceRef, Caller | None]:
        """Return what the actor must administer, and the group or key owner the change names."""
        tenant_id = tenant_of(change)
        tenant = ResourceRef(tenant_id)
        match change:
            case NewGrant():
                return change.grant.target, _group_caller(tenant_id, change.grant.group_id)
            case GrantRevocation():
                stored_grant = sa.select(*_GRANT_COLUMNS).where(
                    AclGrantRow.grant_id == change.grant_id, AclGrantRow.tenant_id == tenant_id
                )
                grant = _grant(await self._one_or_not_found(stored_grant))
                return grant.target, _group_caller(tenant_id, grant.group_id)
            case NewMembership() | MembershipRemoval() | GroupDeletion():
                return tenant, _group_caller(tenant_id, change.group_id)
            case KeyIssue():
                return tenant, change.owner
            case KeyRevocation() | KeyRotation():
                key_id = change.key_id if isinstance(change, KeyRevocation) else change.old_key_id
                stored_key = sa.select(*_KEY_COLUMNS).where(
                    AclApiKeyRow.key_id == key_id, AclApiKeyRow.tenant_id == tenant_id
                )
                return tenant, _key_record(await self._one_or_not_found(stored_key)).owner
            case NewUser() | NewGroup() | TenantBootstrap():
                return tenant, None
            case _:
                assert_never(change)

    async def _one_or_not_found(self, statement: sa.Select[Any]) -> sa.Row[Any]:
        """Return the one row ``statement`` selects, or raise the one not-found error."""
        row = (await self.session.execute(statement)).one_or_none()
        if row is None:
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        return row

    async def _check_group(self, tenant_id: TenantId, group_id: GroupId) -> None:
        if not await self._group_exists(tenant_id, group_id):
            raise _unknown("group not found in tenant", "group_id")

    async def _check_user(self, tenant_id: TenantId, user_id: UserId) -> None:
        if not await self._user_exists(tenant_id, user_id):
            raise _unknown("user not found in tenant", "user_id")

    async def _check_owner(self, owner: Caller) -> None:
        match owner.kind:
            case CallerKind.USER:
                found = await self._user_exists(owner.tenant_id, UserId(owner.id))
            case CallerKind.SERVICE:
                found = await self._group_exists(owner.tenant_id, GroupId(owner.id))
            case _:
                assert_never(owner.kind)
        if not found:
            raise _unknown("key owner not found in tenant", "owner")

    async def _check_grant_target(self, grant: Grant) -> None:
        """Check the group, then the project, then the source under that project.

        A project or source whose removal is under way takes no new grant, because the
        grant would keep the row after its data is gone. The source is read ``FOR SHARE``
        on PostgreSQL: a removal claims it with an update, so either the claim waits and
        its check then finds this grant, or this read waits and finds the claim.
        """
        target = grant.target
        await self._check_group(target.tenant_id, grant.group_id)
        if target.project_id is not None:
            await self._check_grant_project(target.tenant_id, target.project_id)
        if target.source_id is None:
            return
        source = sa.select(SourceRow.status).where(
            SourceRow.id == target.source_id,
            SourceRow.project_id == target.project_id,
            SourceRow.tenant_id == target.tenant_id,
        )
        status = await self.session.scalar(source.with_for_update(read=True))
        if status is None:
            raise _unknown("source not found in the project of the tenant", "source_id")
        if status == "deleting":
            raise _unknown("source is being removed", "source_id")

    async def _check_grant_project(self, tenant_id: TenantId, project_id: ProjectId) -> None:
        """Check that the project exists and no job is deleting this very row."""
        project = await self.session.scalar(
            sa.select(ProjectRow).where(
                ProjectRow.id == project_id, ProjectRow.tenant_id == tenant_id
            )
        )
        if project is None:
            raise _unknown("project not found in tenant", "project_id")
        running = await self.session.scalars(
            sa.select(JobRow).where(
                JobRow.project_id == project_id,
                JobRow.tenant_id == tenant_id,
                JobRow.status == "running",
            )
        )
        if any(is_deleting(job_to_domain(job), project_to_domain(project)) for job in running):
            raise _unknown("project is being removed", "project_id")

    async def _insert_user(self, change: NewUser) -> None:
        values = {
            "user_id": change.user_id,
            "tenant_id": change.tenant_id,
            "email": change.email,
            "display_name": change.display_name,
            "created_at": self.at,
            "created_by": self.actor.principal_id,
        }
        same_email = sa.select(AclUserRow.user_id).where(
            AclUserRow.tenant_id == change.tenant_id,
            sa.func.lower(AclUserRow.email) == change.email,
        )
        await self._insert_unique(AclUserRow, values, own_id=change.user_id, natural=same_email)

    async def _insert_group(self, change: NewGroup) -> None:
        values = {
            "group_id": change.group_id,
            "tenant_id": change.tenant_id,
            "name": change.name,
            "created_at": self.at,
            "created_by": self.actor.principal_id,
        }
        same_name = sa.select(AclGroupRow.group_id).where(
            AclGroupRow.tenant_id == change.tenant_id, AclGroupRow.name == change.name
        )
        await self._insert_unique(AclGroupRow, values, own_id=change.group_id, natural=same_name)

    async def _insert_membership(
        self, tenant_id: TenantId, group_id: GroupId, user_id: UserId
    ) -> None:
        values = {
            "group_id": group_id,
            "user_id": user_id,
            "tenant_id": tenant_id,
            "created_at": self.at,
            "created_by": self.actor.principal_id,
        }
        await self._insert_unique(AclGroupMembershipRow, values, own_id=f"{group_id}:{user_id}")

    async def _insert_grant(self, grant: Grant) -> None:
        """Insert a grant; a held grant on the same group and target wins over the ID clash.

        The target match ignores the role and ``all_tenants``, as ``uq_acl_grants_target``
        does.
        """
        target = grant.target
        values = {
            "grant_id": grant.grant_id,
            "group_id": grant.group_id,
            "tenant_id": target.tenant_id,
            "project_id": target.project_id,
            "source_id": target.source_id,
            "all_tenants": target.all_tenants,
            "role": grant.role.value,
            "created_at": self.at,
            "created_by": self.actor.principal_id,
        }
        same_target = sa.select(AclGrantRow.grant_id).where(
            AclGrantRow.group_id == grant.group_id,
            AclGrantRow.tenant_id == target.tenant_id,
            sa.func.coalesce(AclGrantRow.project_id, "") == (target.project_id or ""),
            sa.func.coalesce(AclGrantRow.source_id, "") == (target.source_id or ""),
        )
        await self._insert_unique(AclGrantRow, values, own_id=grant.grant_id, natural=same_target)

    async def _insert_key(self, issue: KeyIssue) -> None:
        owner = issue.owner
        values = {
            "key_id": issue.key_id,
            "tenant_id": owner.tenant_id,
            "user_id": owner.id if owner.kind is CallerKind.USER else None,
            "group_id": owner.id if owner.kind is CallerKind.SERVICE else None,
            "name": issue.name,
            "secret_hash": issue.secret_hash,
            "environment": issue.environment,
            "created_at": self.at,
            "created_by": self.actor.principal_id,
            "expires_at": issue.expires_at,
            "legacy_owner": issue.legacy_owner,
        }
        await self._insert_unique(AclApiKeyRow, values, own_id=issue.key_id)

    async def _insert_unique(
        self,
        row: type[Base],
        values: Mapping[str, object],
        *,
        own_id: str,
        natural: sa.Select[tuple[str]] | None = None,
    ) -> None:
        """Insert one row, or raise ``HarborAlreadyExistsError`` naming the row in the way.

        The row in the way is the one ``natural`` finds, such as the user with the same
        email, and otherwise the row that holds ``own_id``.
        """
        statement = (
            self._insert_into(row)
            .values(**values)
            .on_conflict_do_nothing()
            .returning(*row.__table__.primary_key)
        )
        if (await self.session.execute(statement)).first() is not None:
            return
        existing = None if natural is None else await self.session.scalar(natural)
        raise HarborAlreadyExistsError(ALREADY_EXISTS_MESSAGE, existing_id=existing or own_id)

    async def _audit(self, change: AccessChange, *, held_by: str | None = None) -> None:
        await self.session.execute(
            sa.insert(AclAuditLogRow).values(
                **audit_row(change, self.actor, self.at, held_by=held_by)
            )
        )

    def _insert_into(self, row: type[Base]) -> SqliteInsert | PostgresInsert:
        """Start an INSERT that understands ``ON CONFLICT`` on this session's dialect."""
        if self.session.get_bind().dialect.name == _SQLITE:
            return sqlite_insert(row)
        return pg_insert(row)

    async def _exists(self, statement: sa.Select[tuple[str]]) -> bool:
        return await self.session.scalar(statement) is not None

    async def _ids(self, statement: sa.Select[tuple[str]]) -> list[str]:
        """Return the selected IDs in code-point order, whatever the database collation."""
        return sorted(await self.session.scalars(statement))

    async def _group_exists(self, tenant_id: TenantId, group_id: GroupId) -> bool:
        return await self._exists(
            sa.select(AclGroupRow.group_id).where(
                AclGroupRow.group_id == group_id, AclGroupRow.tenant_id == tenant_id
            )
        )

    async def _user_exists(self, tenant_id: TenantId, user_id: UserId) -> bool:
        return await self._exists(
            sa.select(AclUserRow.user_id).where(
                AclUserRow.user_id == user_id, AclUserRow.tenant_id == tenant_id
            )
        )


def _group_caller(tenant_id: TenantId, group_id: GroupId) -> Caller:
    """Return a group as the principal a service key of it acts as."""
    return Caller(CallerKind.SERVICE, group_id, tenant_id)


def _unknown(message: str, field: str) -> UnknownReferenceError:
    return UnknownReferenceError(message, details={"field": field})


def _last_admin(group_id: str, user_ids: Sequence[str]) -> HarborInUseError:
    """Return the refusal naming the admin group and its members by ID.

    A refused change cuts every tenant admin's path, so the admins before the change are
    the members of the one group it touches.
    """
    return HarborInUseError(
        LAST_ADMIN_MESSAGE,
        details={"admin_group_ids": [group_id], "admin_user_ids": sorted(user_ids)},
    )


class _Window(NamedTuple):
    """Which page a listing asks for.

    Attributes:
        limit: Page size, already validated by the caller.
        after: Last ID of the previous page, exclusive; ``None`` for the first page.
    """

    limit: int
    after: str | None


async def _read_page[T](
    session: AsyncSession,
    statement: sa.Select[Any],
    id_column: InstrumentedAttribute[str],
    fold: Callable[[sa.Row[Any]], T],
    window: _Window,
) -> AdminPage[T]:
    """Read one page by ``id_column`` in one SELECT; the one extra row only sets the cursor."""
    ordered: _IdColumn = id_column
    if session.get_bind().dialect.name == _POSTGRESQL:
        ordered = id_column.collate(_BYTE_ORDER_COLLATION)
    if window.after is not None:
        statement = statement.where(ordered > window.after)
    rows: Sequence[sa.Row[Any]] = (
        await session.execute(statement.order_by(ordered).limit(window.limit + 1))
    ).all()
    page = rows[: window.limit]
    more = len(rows) > window.limit
    next_cursor = str(getattr(page[-1], id_column.key)) if more else None
    return AdminPage(items=tuple(fold(row) for row in page), next_cursor=next_cursor)


def _user_record(row: sa.Row[Any]) -> UserRecord:
    return UserRecord(UserId(row.user_id), TenantId(row.tenant_id), row.email, row.display_name)


def _group_record(row: sa.Row[Any]) -> GroupRecord:
    return GroupRecord(GroupId(row.group_id), TenantId(row.tenant_id), row.name)


def _grant(row: sa.Row[Any]) -> Grant:
    """Build a grant; a stored role outside the three raises ``ValueError``."""
    target = ResourceRef(
        TenantId(row.tenant_id),
        None if row.project_id is None else ProjectId(row.project_id),
        None if row.source_id is None else SourceId(row.source_id),
        all_tenants=bool(row.all_tenants),
    )
    return Grant(GrantId(row.grant_id), GroupId(row.group_id), target, GrantRole(row.role))


def _owner(row: sa.Row[Any]) -> Caller:
    """Return the user or service group a key row belongs to; the schema allows only one."""
    tenant_id = TenantId(row.tenant_id)
    if row.user_id is not None:
        return Caller(CallerKind.USER, UserId(row.user_id), tenant_id)
    return Caller(CallerKind.SERVICE, GroupId(row.group_id), tenant_id)


def _key_record(row: sa.Row[Any]) -> KeyRecord:
    return KeyRecord(
        ApiKeyId(row.key_id),
        _owner(row),
        row.name,
        row.environment,
        row.created_at,
        row.expires_at,
        row.revoked_at,
        row.legacy_owner,
    )
