"""SqlAccessAdminStore turns database failures into the port's errors without leaking values."""

from __future__ import annotations

import asyncio
import shutil
import time
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.backends.sqlalchemy import enforce_sqlite_foreign_keys
from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
    SqlAccessAdminStore,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.schemas import Base
from harborrag_adapters.repositories.database.control_plane.schemas_access import (
    AclAuditLogRow,
    AclGroupRow,
    AclUserRow,
    TenantRow,
)
from harborrag_core.contracts.errors import (
    AccessChangeNotAppliedError,
    HarborAuthorizationUnavailableError,
    UnknownReferenceError,
)
from harborrag_core.schemas.ids import (
    ApiKeyId,
    GrantId,
    TenantId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.security.access_admin import (
    AuditActor,
    KeyIssue,
    NewGrant,
    NewGroup,
    NewUser,
    TenantBootstrap,
)
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import CANARY_ISSUED_AT, TENANT_A
from harborrag_core.security.grants import Caller, CallerKind, Grant, GrantRole, ResourceRef

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

TENANT_A_ID = TenantId(TENANT_A)
AT = CANARY_ISSUED_AT + timedelta(days=1)
SENTINEL_GRANT_ID = GrantId("gnt_sentinel0bound0value0in0no0message")
ACTOR = AuditActor.system("sentinel-actor")
REFUSE_GRANT_INSERTS = (
    "CREATE TRIGGER trg_test_refuse_grants BEFORE INSERT ON acl_grants "
    "BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed'); END"
)
"""Refuses every grant insert as a foreign key would when a reference vanished in a race."""
UNKNOWN_REFERENCE_MESSAGE = "the change names a missing or mismatched reference"
LOCK_WAIT_SECONDS = 2.0
STATEMENT_DEADLINE_SECONDS = 5.0
HANG_GUARD_SECONDS = 15.0
"""Fails a test whose call would otherwise wait for the held lock forever."""
SERVER_CLOCK = sa.text("SELECT clock_timestamp()")
"""The server's own time, which PostgreSQL measures its lock and statement timeouts on."""
LOCK_NOT_AVAILABLE = "55P03"
"""PostgreSQL's SQLSTATE for a statement that gave up on ``lock_timeout``."""
DEADLINES = ("SET LOCAL lock_timeout = '2s'", "SET LOCAL statement_timeout = '5s'")


@pytest_asyncio.fixture
async def revealing_engine(acl_sqlite_template: Path, tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """Yield an engine on a migrated SQLite copy whose errors show their bound values.

    The control-plane engine hides bound values; this one does not, so only the store
    can keep them out of what it raises. Foreign keys are on, as in production.
    """
    path = tmp_path / "control.db"
    shutil.copyfile(acl_sqlite_template, path)
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", poolclass=NullPool)
    enforce_sqlite_foreign_keys(engine)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.mark.contract
async def test_integrity_error_after_checks_becomes_unknown_reference_without_values(
    revealing_engine: AsyncEngine,
) -> None:
    """A refusal the reference checks did not foresee, as in a race, names no bound value.

    The store cannot tell which reference refused the row, so the error names no field.
    Kills the mutants: ``str(exc)`` copied into the message, and the error raised
    ``from exc`` instead of ``from None``.
    """
    group_id = new_group_id()
    async with revealing_engine.begin() as connection:
        await connection.execute(sa.insert(TenantRow).values(tenant_id=TENANT_A, created_at=AT))
        await connection.execute(
            sa.insert(AclGroupRow).values(
                group_id=group_id, tenant_id=TENANT_A, name="HR", created_at=AT, created_by="seed"
            )
        )
        await connection.execute(sa.text(REFUSE_GRANT_INSERTS))
    store = SqlAccessAdminStore(create_session_factory(revealing_engine))
    grant = Grant(SENTINEL_GRANT_ID, group_id, ResourceRef(TENANT_A_ID), GrantRole.READER)

    with pytest.raises(UnknownReferenceError) as info:
        await store.apply(NewGrant(grant), actor=ACTOR, at=AT)

    error = info.value
    assert SENTINEL_GRANT_ID in str(error.__context__)
    assert str(error) == UNKNOWN_REFERENCE_MESSAGE
    assert error.details == {}
    assert error.__cause__ is None
    assert error.__suppress_context__
    for bound in (SENTINEL_GRANT_ID, group_id, ACTOR.principal_id):
        assert bound not in str(error)
        assert bound not in repr(error.args)
        assert bound not in repr(error.details)


async def _assert_unavailable(dsn: str) -> None:
    """Check that a write and a read through ``dsn`` both raise the unavailable error."""
    engine = create_control_plane_engine(dsn)
    store = SqlAccessAdminStore(create_session_factory(engine))
    change = NewUser(TENANT_A_ID, new_user_id(), "new.person@example.com", "New Person")
    try:
        with pytest.raises(HarborAuthorizationUnavailableError, match="^access store unavailable$"):
            await store.apply(change, actor=ACTOR, at=AT)
        with pytest.raises(HarborAuthorizationUnavailableError, match="^access store unavailable$"):
            await store.list_users(TENANT_A_ID, limit=10, after=None)
    finally:
        await engine.dispose()


@pytest.mark.contract
async def test_unreachable_store_is_unavailable(tmp_path: Path) -> None:
    """A database that cannot be opened makes writes and reads unavailable.

    Kills the mutant that lets the driver's connection error escape untranslated.
    """
    await _assert_unavailable(f"sqlite+aiosqlite:///{tmp_path / 'missing' / 'control.db'}")


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_rejected_login_is_unavailable(acl_postgres_url: sa.URL) -> None:
    """A login the server rejects makes the store unavailable, as an unreachable one does.

    asyncpg raises a rejected password as its own error, outside SQLAlchemy's. Kills the
    mutant that translates only ``SQLAlchemyError`` and ``OSError``.
    """
    rejected = acl_postgres_url.set(password=f"rejected-{new_user_id()}")

    await _assert_unavailable(rejected.render_as_string(hide_password=False))


def _bootstrap(tenant_id: TenantId) -> TenantBootstrap:
    """Return a bootstrap of ``tenant_id`` with a new user, group, admin grant and key."""
    user_id = new_user_id()
    group_id = new_group_id()
    new_key = generate_key("dev")
    return TenantBootstrap(
        NewUser(tenant_id, user_id, "first.admin@example.com", "First Admin"),
        NewGroup(tenant_id, group_id, "tenant-admins"),
        NewGrant(Grant(new_grant_id(), group_id, ResourceRef(tenant_id), GrantRole.ADMIN)),
        KeyIssue(
            ApiKeyId(new_key.key_id),
            Caller(CallerKind.USER, user_id, tenant_id),
            "admin",
            "dev",
            AT + timedelta(days=7),
            new_key.secret_hash,
        ),
    )


async def _server_time(connection: AsyncConnection) -> datetime:
    """Return the database server's time now, read through ``connection``."""
    now = await connection.scalar(SERVER_CLOCK)
    assert isinstance(now, datetime)
    return now


def _sqlstate(error: BaseException) -> str | None:
    """Return the SQLSTATE of the driver error behind ``error``, or ``None`` without one."""
    cause = error.__cause__
    if not isinstance(cause, sa.exc.DBAPIError):
        return None
    sqlstate = getattr(cause.orig, "sqlstate", None)
    return sqlstate if isinstance(sqlstate, str) else None


async def _row_count(engine: AsyncEngine, row: type[Base]) -> int:
    async with engine.connect() as connection:
        return int(await connection.scalar(sa.select(sa.func.count()).select_from(row)) or 0)


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_held_tenant_lock_makes_a_second_bootstrap_unavailable_within_the_lock_wait(
    acl_postgres_url: sa.URL,
) -> None:
    """A bootstrap waiting on a tenant row that another transaction holds gives up in 2 s.

    The other transaction stands for a concurrent bootstrap, or an operator's session,
    that holds ``FOR UPDATE`` on the row. Kills the mutants: the lock wait removed, so the
    bootstrap gives up on the 5 s statement deadline with another SQLSTATE; and both
    deadlines removed, so it waits until the holder ends and the hang guard fails the test.

    PostgreSQL sets its deadlines on its wall clock and checks them only when one of its
    alarms fires. A forward step of that clock, which a host's time sync makes, therefore
    ends the wait early on a monotonic clock and late on the wall clock. So the 2 s floor
    is read on the server's clock, and the 5 s ceiling on the test's monotonic clock.
    """
    engine = create_control_plane_engine(acl_postgres_url.render_as_string(hide_password=False))
    store = SqlAccessAdminStore(create_session_factory(engine))
    async with engine.begin() as connection:
        await connection.execute(sa.insert(TenantRow).values(tenant_id=TENANT_A, created_at=AT))
    try:
        async with engine.connect() as holder:
            await holder.begin()
            await holder.execute(
                sa.select(TenantRow.tenant_id)
                .where(TenantRow.tenant_id == TENANT_A)
                .with_for_update()
            )
            started_on_server = await _server_time(holder)
            started = time.monotonic()
            with pytest.raises(HarborAuthorizationUnavailableError) as refused:
                async with asyncio.timeout(HANG_GUARD_SECONDS):
                    await store.apply(_bootstrap(TENANT_A_ID), actor=ACTOR, at=AT)
            waited = time.monotonic() - started
            waited_on_server = (await _server_time(holder) - started_on_server).total_seconds()
            await holder.rollback()

        assert _sqlstate(refused.value) == LOCK_NOT_AVAILABLE
        assert waited_on_server >= LOCK_WAIT_SECONDS
        assert waited < STATEMENT_DEADLINE_SECONDS
        assert await _row_count(engine, AclUserRow) == 0
        assert await _row_count(engine, AclAuditLogRow) == 0
    finally:
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
async def test_every_transaction_starts_with_the_lock_wait_and_the_statement_deadline(
    acl_postgres_url: sa.URL,
) -> None:
    """A write and a read each set both deadlines for their own transaction first.

    Kills the mutants: either ``SET LOCAL`` removed or its value changed; the deadlines
    set only around ``apply``, so a read waits without bound behind a lock; and ``SET``
    in place of ``SET LOCAL``, which would outlive the transaction on a pooled connection.
    """
    engine = create_control_plane_engine(acl_postgres_url.render_as_string(hide_password=False))
    store = SqlAccessAdminStore(create_session_factory(engine))
    statements: list[str] = []

    def record(*args: object) -> None:
        statements.append(str(args[2]))

    async with engine.connect():
        pass
    sa.event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        await store.apply(_bootstrap(TENANT_A_ID), actor=ACTOR, at=AT)
        written = list(statements)
        statements.clear()
        await store.find_user_by_email(TENANT_A_ID, "first.admin@example.com")
        read = list(statements)
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", record)
        await engine.dispose()

    assert tuple(written[:2]) == DEADLINES
    assert tuple(read[:2]) == DEADLINES
    assert len(read) == len(DEADLINES) + 1


async def test_a_failure_before_the_commit_says_nothing_was_changed(
    revealing_engine: AsyncEngine,
) -> None:
    """The caller may then drop a secret it delivered, instead of keeping it as maybe live.

    Kills the mutants: the error raised without saying so, and its cause left out.
    """
    async with revealing_engine.begin() as connection:
        await connection.execute(sa.text("DROP TABLE acl_audit_log"))
    store = SqlAccessAdminStore(create_session_factory(revealing_engine))

    with pytest.raises(AccessChangeNotAppliedError, match="^access store unavailable$") as info:
        await store.apply(_bootstrap(TENANT_A_ID), actor=ACTOR, at=AT)

    assert "acl_audit_log" in str(info.value.__cause__)
    assert await _row_count(revealing_engine, TenantRow) == 0


async def test_a_failure_of_the_commit_leaves_the_outcome_open(
    revealing_engine: AsyncEngine,
) -> None:
    """A connection lost during the commit may have committed, so nothing may be promised.

    Kills the mutant: every store failure reported as nothing changed, after which the
    bootstrap command deletes the only copy of a live key's secret.
    """

    def lose_connection(connection: sa.Connection) -> None:
        raise ConnectionResetError("lost")

    store = SqlAccessAdminStore(create_session_factory(revealing_engine))
    sa.event.listen(revealing_engine.sync_engine, "commit", lose_connection)

    with pytest.raises(HarborAuthorizationUnavailableError) as info:
        await store.apply(_bootstrap(TENANT_A_ID), actor=ACTOR, at=AT)

    assert type(info.value) is HarborAuthorizationUnavailableError
