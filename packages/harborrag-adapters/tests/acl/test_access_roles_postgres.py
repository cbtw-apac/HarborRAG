"""The search login reads only the permission tables and never changes a grant or the audit log.

Each refused write runs in a session that turned ``default_transaction_read_only``
off, so the grants alone refuse it. The read-only default is a second, separate check.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.access_reader_grants import (
    ACCESS_READER_ROLE,
    ACCESS_SEARCH_LOGIN,
    ACL_READER_COLUMNS,
    ACL_READER_TABLES,
    ACL_TABLES,
    acl_tables_writable,
)
from harborrag_adapters.repositories.database.control_plane.migrations import _build_config
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    create_access_engine,
)
from harborrag_adapters.repositories.database.control_plane.reader_grants import (
    MCP_READER_LOGIN,
)
from harborrag_core.schemas.ids import new_grant_id, new_group_id, new_user_id
from harborrag_core.security.canary_corpus import TENANT_A
from harborrag_core.security.grants import GrantRole

pytestmark = [
    pytest.mark.integration,
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.xdist_group("acl_postgres"),
]

LoginUrl = Callable[[str], Awaitable[sa.URL]]
OWNER = "owner"
INSUFFICIENT_PRIVILEGE = "42501"
NOW = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
_READ_WRITE = {"server_settings": {"default_transaction_read_only": "off"}}
_INSERT_GRANT = (
    "INSERT INTO acl_grants (grant_id, group_id, tenant_id, role, created_at, created_by) "
    "VALUES (:grant_id, :group_id, :tenant, :role, now(), 'test')"
)
_READABLE_COLUMNS = """
    SELECT c.relname, a.attname
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
    JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.oid
    WHERE n.nspname = 'public'
      AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
      AND a.attnum > 0
      AND NOT a.attisdropped
      AND (NOT :readable_only OR has_column_privilege(c.oid, a.attnum, 'SELECT'))
"""
_ACL_GRANTS_SCHEMA = """
    SELECT n.nspname
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
    WHERE c.oid = 'acl_grants'::regclass
"""
_AUDIT_ID_SEQUENCE = "acl_audit_log_audit_id_seq"
_SEQUENCE_UPDATE = (
    f"SELECT has_sequence_privilege(CAST(:role AS name), '{_AUDIT_ID_SEQUENCE}', 'UPDATE')"
)
_ACCESS_DEFAULT_PRIVILEGES = f"""
    SELECT count(DISTINCT acl.oid)
    FROM pg_catalog.pg_default_acl AS acl
    CROSS JOIN LATERAL aclexplode(acl.defaclacl) AS item
    JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = item.grantee
    WHERE grantee.rolname IN ('{ACCESS_SEARCH_LOGIN}', '{ACCESS_READER_ROLE}')
"""


@asynccontextmanager
async def _engine(url: sa.URL, **options: object) -> AsyncIterator[AsyncEngine]:
    """Yield an engine without a pool on ``url``, disposed afterwards."""
    engine = create_async_engine(url, poolclass=NullPool, **options)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _owner_execute(owner_url: sa.URL, statement: str, **values: object) -> None:
    """Run and commit one statement as the owner."""
    async with _engine(owner_url) as engine, engine.begin() as connection:
        await connection.execute(sa.text(statement), values)


async def _owner_script(owner_url: sa.URL, *statements: str) -> None:
    """Run the statements on one connection as the owner, then commit them together."""
    async with _engine(owner_url) as engine, engine.begin() as connection:
        for statement in statements:
            await connection.execute(sa.text(statement))


def _every_row(table: str) -> sa.Select[tuple[object]]:
    """Return a SELECT of every row of ``table``, its name quoted by SQLAlchemy."""
    return sa.select(sa.text("*")).select_from(sa.table(table)).order_by(sa.text("1"))


async def _owner_rows(owner_url: sa.URL, table: str) -> list[tuple[object, ...]]:
    """Return every row of ``table``, read by the owner."""
    async with _engine(owner_url) as engine, engine.connect() as connection:
        result = await connection.execute(_every_row(table))
        return [tuple(row) for row in result]


async def _refusal(
    url: sa.URL, statement: str | sa.Executable, **values: object
) -> ProgrammingError:
    """Run ``statement`` in a read-write session as ``url``'s login and return its refusal."""
    executable = sa.text(statement) if isinstance(statement, str) else statement
    async with _engine(url, connect_args=_READ_WRITE) as engine, engine.connect() as connection:
        with pytest.raises(ProgrammingError) as refused:
            async with connection.begin():
                await connection.execute(executable, values)
    return refused.value


def _sqlstate(error: ProgrammingError) -> object:
    """Return the SQLSTATE PostgreSQL sent with ``error``."""
    return getattr(error.orig, "sqlstate", None)


async def _seed_groups_and_grant(owner_url: sa.URL) -> tuple[str, str]:
    """Insert TENANT_A, two groups and a tenant reader grant for the first; return both groups."""
    granted, other = new_group_id(), new_group_id()
    await _owner_execute(
        owner_url, "INSERT INTO tenants VALUES (:tenant, :now)", tenant=TENANT_A, now=NOW
    )
    for group_id in (granted, other):
        await _owner_execute(
            owner_url,
            "INSERT INTO acl_groups (group_id, tenant_id, name, created_at, created_by) "
            "VALUES (:group_id, :tenant, :group_id, :now, 'test')",
            group_id=group_id,
            tenant=TENANT_A,
            now=NOW,
        )
    await _owner_execute(owner_url, _INSERT_GRANT, **_grant_values(granted))
    return granted, other


def _grant_values(group_id: str) -> dict[str, object]:
    """Return the values of a TENANT_A reader grant for ``group_id``, for ``_INSERT_GRANT``."""
    return {
        "grant_id": new_grant_id(),
        "group_id": group_id,
        "tenant": TENANT_A,
        "role": GrantRole.READER.value,
    }


async def _readable_columns(
    connection: AsyncConnection, *, readable_only: bool
) -> dict[str, set[str]]:
    """Map each public table to its columns, or to those the login may SELECT."""
    result = await connection.execute(sa.text(_READABLE_COLUMNS), {"readable_only": readable_only})
    columns: dict[str, set[str]] = {}
    for table, column in result:
        columns.setdefault(table, set()).add(column)
    return columns


async def test_search_role_cannot_insert_or_delete_grant(
    acl_postgres_url: sa.URL, search_login_url: sa.URL
) -> None:
    """Changing a grant is refused by the grants themselves.

    Kills the mutants: 0053 granting INSERT, or DELETE, on ``acl_grants`` to the
    reader role.
    """
    _granted, other = await _seed_groups_and_grant(acl_postgres_url)
    before = await _owner_rows(acl_postgres_url, "acl_grants")

    for statement, values in (
        (_INSERT_GRANT, _grant_values(other)),
        ("DELETE FROM acl_grants", {}),
    ):
        refused = await _refusal(search_login_url, statement, **values)
        assert _sqlstate(refused) == INSUFFICIENT_PRIVILEGE
        assert "permission denied for table acl_grants" in str(refused)

    assert len(before) == 1
    assert await _owner_rows(acl_postgres_url, "acl_grants") == before


async def test_search_role_cannot_read_users_or_audit_log(search_login_url: sa.URL) -> None:
    """Kills the mutants: ``acl_users`` or ``acl_audit_log`` in 0053's frozen list."""
    for table in ("acl_users", "acl_audit_log"):
        refused = await _refusal(search_login_url, _every_row(table))
        assert _sqlstate(refused) == INSUFFICIENT_PRIVILEGE
        assert f"permission denied for table {table}" in str(refused)


async def test_search_login_reads_exactly_the_mirrored_tables_and_columns(
    search_login_url: sa.URL,
) -> None:
    """The login reads whole mirrored tables and only the listed columns of the others.

    Kills the mutants: a whole-table grant on ``sources``, which exposes its
    credentials, a whole-table grant on ``documents``, which exposes ``source_item_id``
    (it can hold file paths), and a grant on ``acl_users`` or ``document_versions``.
    """
    async with _engine(search_login_url) as engine, engine.connect() as connection:
        readable = await _readable_columns(connection, readable_only=True)
        every_column = await _readable_columns(connection, readable_only=False)
        await connection.execute(sa.text("SELECT id, project_id, tenant_id FROM sources"))
        await connection.execute(
            sa.text(
                "SELECT document_id, tenant_id, project_id, source_id, "
                "active_document_version_id FROM documents"
            )
        )

    credentials = await _refusal(search_login_url, "SELECT credentials FROM sources")
    item_ids = await _refusal(search_login_url, "SELECT source_item_id FROM documents")

    assert set(readable) == ACL_READER_TABLES
    for table in ACL_READER_TABLES:
        assert readable[table] == ACL_READER_COLUMNS.get(table, every_column[table])
    assert "permission denied for table sources" in str(credentials)
    assert "permission denied for table documents" in str(item_ids)


async def test_search_login_sessions_are_read_only_by_default(search_login_url: sa.URL) -> None:
    """Kills the mutant ``default_transaction_read_only`` missing from ``harborrag_search``."""
    async with _engine(search_login_url) as engine, engine.connect() as connection:
        setting = await connection.scalar(sa.text("SHOW default_transaction_read_only"))

    assert setting == "on"


@pytest.mark.parametrize("login", [OWNER, MCP_READER_LOGIN, ACCESS_SEARCH_LOGIN])
async def test_audit_log_append_only_for_every_application_role(
    login: str, acl_postgres_url: sa.URL, acl_login_url: LoginUrl
) -> None:
    """UPDATE, DELETE and TRUNCATE of an audit entry are refused for every login.

    The owner hits the triggers. The other logins have no grant on the table at all.
    Kills the mutant: the row trigger present but the TRUNCATE trigger missing.
    """
    await _owner_execute(
        acl_postgres_url,
        "INSERT INTO acl_audit_log "
        "(occurred_at, tenant_id, actor, action, target_kind, target_id, details) "
        "VALUES (:now, :tenant, :actor, 'grant.create', 'grant', :target, '{}'::jsonb)",
        now=NOW,
        tenant=TENANT_A,
        actor=f"user:{new_user_id()}",
        target=new_grant_id(),
    )
    before = await _owner_rows(acl_postgres_url, "acl_audit_log")
    url = acl_postgres_url if login == OWNER else await acl_login_url(login)
    expected = "append-only" if login == OWNER else "permission denied for table acl_audit_log"

    for statement in (
        "UPDATE acl_audit_log SET action = 'forged'",
        "DELETE FROM acl_audit_log",
        "TRUNCATE acl_audit_log",
    ):
        refused = await _refusal(url, statement)
        assert _sqlstate(refused) == INSUFFICIENT_PRIVILEGE
        assert expected in str(refused)

    assert len(before) == 1
    assert await _owner_rows(acl_postgres_url, "acl_audit_log") == before


async def test_acl_tables_writable_is_empty_for_search_login_and_lists_tables_for_owner(
    acl_postgres_url: sa.URL, search_login_url: sa.URL
) -> None:
    """The search login writes and creates nothing; the owner writes and creates everywhere."""
    async with _engine(search_login_url) as search, _engine(acl_postgres_url) as owner:
        assert await acl_tables_writable(search) == ()
        assert await acl_tables_writable(owner) == (
            *sorted(ACL_TABLES | ACL_READER_TABLES),
            f"database {acl_postgres_url.database}",
            "schema public",
        )


@pytest.mark.parametrize("privilege", ["INSERT (role)", "UPDATE (role)", "DELETE", "TRUNCATE"])
async def test_acl_tables_writable_lists_a_table_for_any_one_write_privilege(
    privilege: str, acl_postgres_url: sa.URL, search_login_url: sa.URL
) -> None:
    """One write privilege, inherited through the reader role, is enough to list the table.

    Kills the mutants: any one of the four privileges left out of the check, and INSERT
    or UPDATE checked with ``has_table_privilege``, which is blind to column grants.
    """
    await _owner_execute(
        acl_postgres_url, f"GRANT {privilege} ON acl_grants TO {ACCESS_READER_ROLE}"
    )

    async with _engine(search_login_url) as search:
        assert await acl_tables_writable(search) == ("acl_grants",)


@dataclass(frozen=True)
class _Escalation:
    """A login setup that reaches an access table without a direct write grant.

    Attributes:
        statements: Owner statements run on the test database; ``{login}`` names the
            scratch login, ``{role}`` a scratch role beside it and ``{database}`` the
            test database.
        writable: What the check must list for the login once they ran, with the same
            names filled in.
    """

    statements: tuple[str, ...]
    writable: tuple[str, ...]


_EVERY_CHECKED_TABLE = tuple(sorted(ACL_TABLES | ACL_READER_TABLES))
_SCRATCH_ROLES = sa.text(
    "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname IN :roles"
).bindparams(sa.bindparam("roles", expanding=True))
_ESCALATIONS = {
    "createrole": _Escalation(("ALTER ROLE {login} CREATEROLE",), _EVERY_CHECKED_TABLE),
    "noinherit-member-of-the-owner-after-revoke": _Escalation(
        (
            "CREATE ROLE {role} NOLOGIN",
            "ALTER TABLE tenants OWNER TO {role}",
            "REVOKE ALL ON tenants FROM {role}",
            "GRANT {role} TO {login}",
            "ALTER ROLE {login} NOINHERIT",
        ),
        ("tenants",),
    ),
    "noinherit-member-of-a-writer": _Escalation(
        (
            "CREATE ROLE {role} NOLOGIN",
            "GRANT DELETE ON tenants TO {role}",
            "GRANT {role} TO {login}",
            "ALTER ROLE {login} NOINHERIT",
        ),
        ("tenants",),
    ),
    "trigger": _Escalation(
        (f"GRANT TRIGGER ON acl_grants TO {ACCESS_READER_ROLE}",), ("acl_grants",)
    ),
    "member-of-a-createrole-role": _Escalation(
        ("CREATE ROLE {role} NOLOGIN CREATEROLE", "GRANT {role} TO {login}"),
        _EVERY_CHECKED_TABLE,
    ),
    "owns-schema-public": _Escalation(
        ("ALTER SCHEMA public OWNER TO {login}",), (*_EVERY_CHECKED_TABLE, "schema public")
    ),
    "create-on-database": _Escalation(
        ('GRANT CREATE ON DATABASE "{database}" TO {login}',), ("database {database}",)
    ),
    "temporary-on-database": _Escalation(
        ('GRANT TEMPORARY ON DATABASE "{database}" TO {login}',), ("database {database}",)
    ),
    "create-on-another-schema": _Escalation(
        ("CREATE SCHEMA {role}", "GRANT CREATE ON SCHEMA {role} TO {login}"),
        ("schema {role}",),
    ),
    "references-on-acl-grants": _Escalation(
        (f"GRANT REFERENCES (grant_id) ON acl_grants TO {ACCESS_READER_ROLE}",), ("acl_grants",)
    ),
    "sequence-update": _Escalation(
        (f"GRANT UPDATE ON SEQUENCE acl_audit_log_audit_id_seq TO {ACCESS_READER_ROLE}",),
        ("acl_audit_log",),
    ),
    "pg-execute-server-program": _Escalation(
        ("GRANT pg_execute_server_program TO {login}",), _EVERY_CHECKED_TABLE
    ),
    "pg-write-server-files": _Escalation(
        ("GRANT pg_write_server_files TO {login}",), _EVERY_CHECKED_TABLE
    ),
    "pg-read-server-files": _Escalation(
        ("GRANT pg_read_server_files TO {login}",), _EVERY_CHECKED_TABLE
    ),
    "database-owner-with-public-owned-by-another-role": _Escalation(
        (
            "ALTER SCHEMA public OWNER TO CURRENT_USER",
            'ALTER DATABASE "{database}" OWNER TO {login}',
        ),
        (*_EVERY_CHECKED_TABLE, "database {database}"),
    ),
    "member-of-a-writer-hidden-by-a-default-role": _Escalation(
        (
            "CREATE ROLE {role} NOLOGIN",
            "GRANT INSERT ON acl_grants TO {role}",
            "GRANT {role} TO {login}",
            "ALTER ROLE {login} NOINHERIT",
            f"ALTER ROLE {{login}} SET role = {ACCESS_READER_ROLE}",
        ),
        ("acl_grants",),
    ),
    "expected-table-missing": _Escalation(
        ("CREATE SCHEMA {role}", "ALTER TABLE acl_users SET SCHEMA {role}"), ("acl_users",)
    ),
}


async def _drop_scratch_roles(owner_url: sa.URL, *roles: str) -> None:
    """Hand back what each scratch role owns on the test database, then drop the role."""
    async with _engine(owner_url) as engine, engine.begin() as connection:
        existing = set(await connection.scalars(_SCRATCH_ROLES, {"roles": list(roles)}))
        for role in roles:
            if role in existing:
                await connection.execute(sa.text(f"REASSIGN OWNED BY {role} TO CURRENT_USER"))
                await connection.execute(sa.text(f"DROP OWNED BY {role}"))
                await connection.execute(sa.text(f"DROP ROLE {role}"))


@pytest.mark.parametrize("case", list(_ESCALATIONS))
async def test_acl_tables_writable_lists_tables_reached_without_a_direct_write_grant(
    case: str, acl_postgres_url: sa.URL, acl_login_url: LoginUrl
) -> None:
    """A login that can write to or block an access table by any route is listed.

    A scratch login that reads through the reader role gets ``()`` first. Then one
    setup is applied, and the check must list what it opens. ``harborrag_search`` is
    never changed, because roles are server-wide.

    Kills the mutants:
    - ``createrole``: the check ignores ``rolcreaterole``.
    - ``noinherit-member-of-the-owner-after-revoke``: the table owner not checked, so
      an owner that revoked its own privileges, and can grant them back, is missed.
    - ``noinherit-member-of-a-writer``: the check uses only ``current_user``'s own
      privileges, or ``pg_has_role(…, 'USAGE')``, which skips roles reached only by
      SET ROLE.
    - ``trigger``: TRIGGER not checked.
    - ``member-of-a-createrole-role``: role attributes checked on ``current_user`` only.
    - ``owns-schema-public``: schema ownership not checked; the owner may DROP a table.
    - ``create-on-database``: database CREATE not checked. The login could create a
      schema named after itself, whose own ``acl_grants`` its default ``search_path``
      reads before ``public``'s.
    - ``temporary-on-database``: database TEMPORARY not checked. A temporary
      ``acl_grants`` would be read before ``public``'s on that pooled connection.
    - ``create-on-another-schema``: CREATE on schemas other than ``public`` not checked.
    - ``references-on-acl-grants``: REFERENCES not checked, or checked with
      ``has_table_privilege``, which is blind to this column grant. A foreign key from
      the login's own table would pin grant rows against the owner's DELETE.
    - ``sequence-update``: sequence UPDATE not checked; ``setval`` to the maximum makes
      every later audit insert fail.
    - ``pg-execute-server-program``, ``pg-write-server-files``,
      ``pg-read-server-files``: that server role not treated like SUPERUSER.
    - ``database-owner-with-public-owned-by-another-role``: database owner not checked;
      it could set ``default_transaction_read_only`` for every later session.
    - ``expected-table-missing``: a table the query cannot find is left out, not
      reported.
    - ``member-of-a-writer-hidden-by-a-default-role``: the check keys on ``current_user``,
      which ``ALTER ROLE <login> SET role = <reader role>`` changes at session start,
      so the login's own membership of a writer role goes unseen.
    """
    escalation = _ESCALATIONS[case]
    suffix = uuid4().hex[:12]
    names = {
        "login": f"acl_probe_{suffix}",
        "role": f"acl_probe_role_{suffix}",
        "database": str(acl_postgres_url.database),
    }
    await _owner_execute(
        acl_postgres_url, f"CREATE ROLE {names['login']} NOLOGIN IN ROLE {ACCESS_READER_ROLE}"
    )
    try:
        async with _engine(await acl_login_url(names["login"])) as probe:
            before = await acl_tables_writable(probe)
            for statement in escalation.statements:
                await _owner_execute(acl_postgres_url, statement.format(**names))
            after = await acl_tables_writable(probe)
    finally:
        await _drop_scratch_roles(acl_postgres_url, names["login"], names["role"])

    assert before == ()
    assert after == tuple(name.format(**names) for name in escalation.writable)


async def test_access_engine_reads_public_tables_whatever_the_login_search_path(
    acl_postgres_url: sa.URL, acl_login_url: LoginUrl
) -> None:
    """The login's own ``search_path`` cannot put a shadow ``acl_grants`` before ``public``.

    A scratch login owns a schema named after itself, holding its own ``acl_grants``,
    and sets its ``search_path`` to that schema first. A plain session follows it; a
    session of ``create_access_engine`` still resolves ``acl_grants`` in ``public``.
    Kills the mutant: ``search_path`` missing from the engine's ``server_settings``.
    """
    login = f"acl_probe_{uuid4().hex[:12]}"
    for statement in (
        f"CREATE ROLE {login} NOLOGIN IN ROLE {ACCESS_READER_ROLE}",
        f"CREATE SCHEMA {login} AUTHORIZATION {login}",
        f"CREATE TABLE {login}.acl_grants (grant_id text)",
        f"ALTER ROLE {login} SET search_path = {login}, public",
    ):
        await _owner_execute(acl_postgres_url, statement)
    try:
        url = await acl_login_url(login)
        async with _engine(url) as plain, plain.connect() as connection:
            plain_path = await connection.scalar(sa.text("SHOW search_path"))
            plain_schema = await connection.scalar(sa.text(_ACL_GRANTS_SCHEMA))
        access = create_access_engine(
            url.render_as_string(hide_password=False), lookup_timeout=timedelta(seconds=5)
        )
        try:
            async with access.connect() as connection:
                access_path = await connection.scalar(sa.text("SHOW search_path"))
                access_schema = await connection.scalar(sa.text(_ACL_GRANTS_SCHEMA))
        finally:
            await access.dispose()
    finally:
        await _drop_scratch_roles(acl_postgres_url, login)

    assert (plain_path, plain_schema) == (f"{login}, public", login)
    assert (access_path, access_schema) == ("public", "public")


async def test_downgrade_revokes_the_reader_grants(
    acl_postgres_url: sa.URL, search_login_url: sa.URL
) -> None:
    """After a downgrade to 0052 the login reads no public table; an upgrade restores it."""
    config = _build_config(acl_postgres_url.render_as_string(hide_password=False))

    await asyncio.to_thread(command.downgrade, config, "0052")
    async with _engine(search_login_url) as engine, engine.connect() as connection:
        readable_after_downgrade = await _readable_columns(connection, readable_only=True)
    await asyncio.to_thread(command.upgrade, config, "head")
    async with _engine(search_login_url) as engine, engine.connect() as connection:
        readable_after_upgrade = await _readable_columns(connection, readable_only=True)

    assert readable_after_downgrade == {}
    assert set(readable_after_upgrade) == ACL_READER_TABLES


async def test_migrated_database_gives_public_no_temporary_tables(
    acl_postgres_url: sa.URL, acl_postgres_template: str
) -> None:
    """After 0053 the search login cannot reach a temporary schema through PUBLIC.

    The migrations ran on the template, and each test's copy gets the revoke again from
    its fixture, so this reads the template. Kills the mutant that drops 0053's revoke,
    which lets every login create a temporary ``acl_grants``.
    """
    async with _engine(acl_postgres_url) as engine, engine.connect() as connection:
        may_create_temporary = await connection.scalar(
            sa.text("SELECT has_database_privilege(:login, :database, 'TEMPORARY')"),
            {"login": ACCESS_SEARCH_LOGIN, "database": acl_postgres_template},
        )

    assert may_create_temporary is False


async def test_upgrade_takes_the_access_roles_out_of_a_writer_role(
    acl_postgres_url: sa.URL, search_login_url: sa.URL
) -> None:
    """0053 revokes the access roles' other memberships, so none lends them a write.

    Kills the mutant without that revoke: through the writer role the login could
    delete grants, which the write check reports as ``acl_grants``.
    """
    writer = f"acl_probe_writer_{uuid4().hex[:12]}"
    config = _build_config(acl_postgres_url.render_as_string(hide_password=False))
    await _owner_execute(acl_postgres_url, f"CREATE ROLE {writer} NOLOGIN")
    try:
        for statement in (
            f"GRANT DELETE ON acl_grants TO {writer}",
            f"GRANT {writer} TO {ACCESS_SEARCH_LOGIN}",
            f"GRANT {writer} TO {ACCESS_READER_ROLE}",
        ):
            await _owner_execute(acl_postgres_url, statement)
        async with _engine(search_login_url) as search:
            before = await acl_tables_writable(search)
        await asyncio.to_thread(command.downgrade, config, "0052")
        await asyncio.to_thread(command.upgrade, config, "head")
        async with _engine(search_login_url) as search:
            after = await acl_tables_writable(search)
    finally:
        await _drop_scratch_roles(acl_postgres_url, writer)

    assert before == ("acl_grants",)
    assert after == ()


_DIRECT_MEMBERSHIP = sa.text(
    """
    SELECT EXISTS (
        SELECT FROM pg_catalog.pg_auth_members AS m
        JOIN pg_catalog.pg_roles AS granted ON granted.oid = m.roleid
        JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = m.member
        WHERE granted.rolname = :granted AND grantee.rolname = :member
    )
    """
)


async def test_upgrade_grants_the_reader_role_directly_when_reached_through_another(
    acl_postgres_url: sa.URL, search_login_url: sa.URL
) -> None:
    """0053 grants the reader role to the login itself, so the cleanup cannot cut it off.

    Kills the mutant that skips the grant when the login already reaches the reader
    role through another role: the cleanup revokes that role, and the login could then
    read none of the access tables.
    """
    bridge = f"acl_probe_bridge_{uuid4().hex[:12]}"
    config = _build_config(acl_postgres_url.render_as_string(hide_password=False))
    await _owner_execute(acl_postgres_url, f"CREATE ROLE {bridge} NOLOGIN")
    try:
        for statement in (
            f"REVOKE {ACCESS_READER_ROLE} FROM {ACCESS_SEARCH_LOGIN}",
            f"GRANT {ACCESS_READER_ROLE} TO {bridge}",
            f"GRANT {bridge} TO {ACCESS_SEARCH_LOGIN}",
        ):
            await _owner_execute(acl_postgres_url, statement)
        await asyncio.to_thread(command.downgrade, config, "0052")
        await asyncio.to_thread(command.upgrade, config, "head")
        async with _engine(acl_postgres_url) as owner, owner.connect() as connection:
            direct = await connection.scalar(
                _DIRECT_MEMBERSHIP, {"granted": ACCESS_READER_ROLE, "member": ACCESS_SEARCH_LOGIN}
            )
            bridged = await connection.scalar(
                _DIRECT_MEMBERSHIP, {"granted": bridge, "member": ACCESS_SEARCH_LOGIN}
            )
        async with _engine(search_login_url) as search, search.connect() as connection:
            grants = await connection.scalar(sa.text("SELECT count(*) FROM acl_grants"))
    finally:
        await _drop_scratch_roles(acl_postgres_url, bridge)
        await _owner_execute(
            acl_postgres_url, f"GRANT {ACCESS_READER_ROLE} TO {ACCESS_SEARCH_LOGIN}"
        )

    assert (direct, bridged) == (True, False)
    assert grants == 0


@pytest.mark.parametrize("privilege", ["DELETE", "UPDATE (role)"])
async def test_upgrade_stops_while_public_holds_a_privilege_on_an_access_table(
    privilege: str, acl_postgres_url: sa.URL
) -> None:
    """0053 refuses to finish while PUBLIC, and so the search login, may change a grant.

    It names the table and does not revoke the grant itself. Kills the mutants that
    check only named roles, which skips PUBLIC, and that read table grants only, which
    misses the column grant.
    """
    config = _build_config(acl_postgres_url.render_as_string(hide_password=False))
    await asyncio.to_thread(command.downgrade, config, "0052")
    await _owner_execute(acl_postgres_url, f"GRANT {privilege} ON acl_grants TO PUBLIC")

    with pytest.raises(
        sa.exc.DBAPIError, match="PUBLIC holds privileges on access tables: acl_grants"
    ):
        await asyncio.to_thread(command.upgrade, config, "head")


async def _owner_scalar(owner_url: sa.URL, statement: str, **values: object) -> object:
    """Return the one value ``statement`` selects, read by the owner."""
    async with _engine(owner_url) as engine, engine.connect() as connection:
        return await connection.scalar(sa.text(statement), values)


@pytest.mark.parametrize("grantee", [ACCESS_SEARCH_LOGIN, ACCESS_READER_ROLE])
async def test_0055_revokes_sequence_privileges_from_the_access_roles(
    grantee: str, acl_postgres_url: sa.URL, search_login_url: sa.URL
) -> None:
    """An audit-ID sequence UPDATE granted before 0055 is gone after it.

    The write check refuses the login before 0055 and passes it after. Kills the mutant
    that drops the sequence revoke.
    """
    config = _build_config(acl_postgres_url.render_as_string(hide_password=False))
    await asyncio.to_thread(command.downgrade, config, "0054")
    await _owner_execute(
        acl_postgres_url, f"GRANT UPDATE ON SEQUENCE {_AUDIT_ID_SEQUENCE} TO {grantee}"
    )
    async with _engine(search_login_url) as search:
        writable_before = await acl_tables_writable(search)

    await asyncio.to_thread(command.upgrade, config, "head")

    async with _engine(search_login_url) as search:
        writable_after = await acl_tables_writable(search)
    can_update = await _owner_scalar(acl_postgres_url, _SEQUENCE_UPDATE, role=grantee)
    assert writable_before == ("acl_audit_log",)
    assert writable_after == ()
    assert can_update is False


async def test_0055_stops_while_another_role_still_grants_a_sequence_to_an_access_role(
    acl_postgres_url: sa.URL,
) -> None:
    """A revoke removes only the owner's own grants, and reports success for the rest.

    0055 names the sequence, the grantee and the grantor, and the database stays at 0054.
    Kills the mutant: the revokes run without reading back what is left.
    """
    config = _build_config(acl_postgres_url.render_as_string(hide_password=False))
    await asyncio.to_thread(command.downgrade, config, "0054")
    grantor = f"acl_grantor_{uuid4().hex[:12]}"
    await _owner_execute(acl_postgres_url, f"CREATE ROLE {grantor} NOLOGIN")
    try:
        await _owner_script(
            acl_postgres_url,
            f"GRANT UPDATE ON SEQUENCE {_AUDIT_ID_SEQUENCE} TO {grantor} WITH GRANT OPTION",
            f"SET LOCAL ROLE {grantor}",
            f"GRANT UPDATE ON SEQUENCE {_AUDIT_ID_SEQUENCE} TO {ACCESS_SEARCH_LOGIN}",
        )

        with pytest.raises(sa.exc.DBAPIError) as refusal:
            await asyncio.to_thread(command.upgrade, config, "0055")
        stamped = await _owner_scalar(acl_postgres_url, "SELECT version_num FROM alembic_version")
    finally:
        await _owner_script(
            acl_postgres_url,
            f"REVOKE ALL ON SEQUENCE {_AUDIT_ID_SEQUENCE} FROM {grantor} CASCADE",
            f"DROP ROLE {grantor}",
        )

    assert f"{_AUDIT_ID_SEQUENCE} to {ACCESS_SEARCH_LOGIN} by {grantor}" in str(refusal.value)
    assert stamped == "0054"


async def test_0055_removes_default_privileges_that_give_the_access_roles_sequences_or_tables(
    acl_postgres_url: sa.URL,
) -> None:
    """Default privileges that would give either access role a later sequence or table go.

    Kills the mutants: only table default privileges removed, as 0053 did, and only
    sequence default privileges removed.
    """
    config = _build_config(acl_postgres_url.render_as_string(hide_password=False))
    await asyncio.to_thread(command.downgrade, config, "0054")
    for statement in (
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT USAGE, UPDATE ON SEQUENCES TO {ACCESS_SEARCH_LOGIN}",
        f"ALTER DEFAULT PRIVILEGES GRANT SELECT ON SEQUENCES TO {ACCESS_READER_ROLE}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT INSERT ON TABLES TO {ACCESS_READER_ROLE}",
    ):
        await _owner_execute(acl_postgres_url, statement)
    before = await _owner_scalar(acl_postgres_url, _ACCESS_DEFAULT_PRIVILEGES)

    await asyncio.to_thread(command.upgrade, config, "head")

    assert before == 3
    assert await _owner_scalar(acl_postgres_url, _ACCESS_DEFAULT_PRIVILEGES) == 0
