"""The MCP login reads its allow-list only, and its start-up check sees every other route.

Roles are server-wide, so each escalation case changes a scratch login that reads
through ``harborrag_mcp_read``, never ``harborrag_mcp`` itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

import pytest
import sqlalchemy as sa

from harborrag_adapters.repositories.database.control_plane.reader_grants import (
    MCP_READER_LOGIN,
    MCP_READER_TABLES,
    tables_beyond_reader_grants,
)

from .conftest import LoginUrl
from .test_access_roles_postgres import _drop_scratch_roles, _engine, _owner_execute, _refusal

pytestmark = [
    pytest.mark.integration,
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.xdist_group("acl_postgres"),
]

MCP_READER_ROLE = "harborrag_mcp_read"
EVERY_TABLE = "{every table}"
"""Stands for every public table outside the allow-list in an expected answer."""
EVERY_WRITE = "{every write}"
"""Stands for ``write <table>`` for every public table, allow-listed ones included."""

_PUBLIC_TABLES = sa.text(
    """
    SELECT c.relname
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public'
      AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
      AND NOT EXISTS (
          SELECT FROM pg_catalog.pg_depend AS d
          WHERE d.classid = 'pg_catalog.pg_class'::regclass
            AND d.objid = c.oid
            AND d.deptype = 'e'
      )
    """
)


@dataclass(frozen=True)
class _Route:
    """A setup that lets a login read off the allow-list, write, or create.

    Attributes:
        statements: Owner statements run on the test database; ``{login}`` names the
            scratch login, ``{role}`` a scratch role beside it and ``{database}`` the
            test database.
        reached: What the check must list for the login once they ran, with the same
            names filled in; ``EVERY_TABLE`` stands for every table off the list and
            ``EVERY_WRITE`` for a write entry of every table.
    """

    statements: tuple[str, ...]
    reached: tuple[str, ...]


_ROUTES = {
    "default-role-hides-a-reader-membership": _Route(
        (
            "CREATE ROLE {role} NOLOGIN",
            "GRANT SELECT ON acl_users TO {role}",
            "GRANT {role} TO {login}",
            f"ALTER ROLE {{login}} SET role = {MCP_READER_ROLE}",
        ),
        ("acl_users",),
    ),
    "noinherit-member-of-a-reader": _Route(
        (
            "CREATE ROLE {role} NOLOGIN",
            "GRANT SELECT ON sources TO {role}",
            "GRANT {role} TO {login}",
            "ALTER ROLE {login} NOINHERIT",
        ),
        ("sources",),
    ),
    "column-grant": _Route(("GRANT SELECT (id) ON sources TO {login}",), ("sources",)),
    "member-of-the-owner-after-revoke": _Route(
        (
            "CREATE ROLE {role} NOLOGIN",
            "ALTER TABLE acl_users OWNER TO {role}",
            "REVOKE ALL ON acl_users FROM {role}",
            "GRANT {role} TO {login}",
        ),
        ("acl_users", "write acl_users"),
    ),
    "createrole": _Route(("ALTER ROLE {login} CREATEROLE",), (EVERY_TABLE, EVERY_WRITE)),
    "member-of-a-createrole-role": _Route(
        ("CREATE ROLE {role} NOLOGIN CREATEROLE", "GRANT {role} TO {login}"),
        (EVERY_TABLE, EVERY_WRITE),
    ),
    "pg-read-all-data": _Route(("GRANT pg_read_all_data TO {login}",), (EVERY_TABLE,)),
    "pg-execute-server-program": _Route(
        ("GRANT pg_execute_server_program TO {login}",), (EVERY_TABLE, EVERY_WRITE)
    ),
    "pg-read-server-files": _Route(
        ("GRANT pg_read_server_files TO {login}",), (EVERY_TABLE, EVERY_WRITE)
    ),
    "pg-write-server-files": _Route(
        ("GRANT pg_write_server_files TO {login}",), (EVERY_TABLE, EVERY_WRITE)
    ),
    "pg-write-all-data": _Route(
        ("GRANT pg_write_all_data TO {login}",), (EVERY_TABLE, EVERY_WRITE)
    ),
    "insert-on-acl-api-keys": _Route(
        ("GRANT INSERT ON acl_api_keys TO {login}",), ("write acl_api_keys",)
    ),
    "column-update-on-acl-api-keys-through-a-noinherit-role": _Route(
        (
            "CREATE ROLE {role} NOLOGIN",
            "GRANT UPDATE (revoked_at) ON acl_api_keys TO {role}",
            "GRANT {role} TO {login}",
            "ALTER ROLE {login} NOINHERIT",
        ),
        ("write acl_api_keys",),
    ),
    "delete-on-documents": _Route(("GRANT DELETE ON documents TO {login}",), ("write documents",)),
    "truncate-on-setting-overrides": _Route(
        ("GRANT TRUNCATE ON setting_overrides TO {login}",), ("write setting_overrides",)
    ),
    "trigger-on-acl-api-keys": _Route(
        ("GRANT TRIGGER ON acl_api_keys TO {login}",), ("write acl_api_keys",)
    ),
    "references-on-acl-api-keys": _Route(
        ("GRANT REFERENCES (key_id) ON acl_api_keys TO {login}",), ("write acl_api_keys",)
    ),
    "sequence-update": _Route(
        ("GRANT UPDATE ON SEQUENCE acl_audit_log_audit_id_seq TO {login}",),
        ("write acl_audit_log",),
    ),
    "member-of-the-acl-api-keys-owner-after-revoke": _Route(
        (
            "CREATE ROLE {role} NOLOGIN",
            "ALTER TABLE acl_api_keys OWNER TO {role}",
            "REVOKE ALL ON acl_api_keys FROM {role}",
            "GRANT {role} TO {login}",
        ),
        ("write acl_api_keys",),
    ),
    "create-on-database": _Route(
        ('GRANT CREATE ON DATABASE "{database}" TO {login}',), ("database {database}",)
    ),
    "temporary-on-database": _Route(
        ('GRANT TEMPORARY ON DATABASE "{database}" TO {login}',), ("database {database}",)
    ),
    "create-on-another-schema": _Route(
        ("CREATE SCHEMA {role}", "GRANT CREATE ON SCHEMA {role} TO {login}"), ("schema {role}",)
    ),
    "owns-schema-public-after-revoke": _Route(
        ("ALTER SCHEMA public OWNER TO {login}", "REVOKE CREATE ON SCHEMA public FROM {login}"),
        ("schema public",),
    ),
    "database-owner-after-revoke": _Route(
        (
            'ALTER DATABASE "{database}" OWNER TO {login}',
            'REVOKE CREATE ON DATABASE "{database}" FROM {login}',
        ),
        ("database {database}", "schema public"),
    ),
}


async def _public_tables(owner_url: sa.URL) -> tuple[str, ...]:
    """Return every public table, extensions' left out, sorted."""
    async with _engine(owner_url) as engine, engine.connect() as connection:
        return tuple(sorted(await connection.scalars(_PUBLIC_TABLES)))


def _expected(route: _Route, names: dict[str, str], tables: tuple[str, ...]) -> tuple[str, ...]:
    """Return what the check must list after ``route``, with names and tables filled in."""
    stand_ins = {
        EVERY_TABLE: [table for table in tables if table not in MCP_READER_TABLES],
        EVERY_WRITE: [f"write {table}" for table in tables],
    }
    reached: list[str] = []
    for name in route.reached:
        reached.extend(stand_ins[name] if name in stand_ins else [name.format(**names)])
    return tuple(reached)


async def test_mcp_login_reads_acl_api_keys_only_within_its_allow_list(
    acl_postgres_url: sa.URL, acl_login_url: LoginUrl
) -> None:
    """At head the MCP login reads ``acl_api_keys``, no longer ``mcp_api_keys``, and passes.

    The database owner reaches every table, the database and its schema. Kills the mutants:
    ``mcp_api_keys`` left granted, which stops the MCP server from starting, and an owner
    login answered with nothing because it is not named ``harborrag_mcp``.
    """
    url = await acl_login_url(MCP_READER_LOGIN)

    everything = _Route((), (EVERY_TABLE, EVERY_WRITE, "database {database}", "schema public"))
    names = {"database": str(acl_postgres_url.database)}
    tables = await _public_tables(acl_postgres_url)

    async with _engine(url) as mcp, _engine(acl_postgres_url) as owner:
        reach = await tables_beyond_reader_grants(mcp)
        owner_reach = await tables_beyond_reader_grants(owner)
        async with mcp.connect() as connection:
            await connection.execute(sa.text("SELECT key_id, secret_hash FROM acl_api_keys"))
    refused = await _refusal(url, "SELECT key_id FROM mcp_api_keys")

    assert (reach.login, reach.beyond) == (MCP_READER_LOGIN, ())
    assert owner_reach.login == acl_postgres_url.username
    assert owner_reach.beyond == _expected(everything, names, tables)
    assert "permission denied for table mcp_api_keys" in str(refused)


@pytest.mark.parametrize("case", list(_ROUTES))
async def test_mcp_check_lists_what_the_login_reaches_beyond_its_allow_list(
    case: str,
    acl_postgres_url: sa.URL,
    acl_login_url: LoginUrl,
) -> None:
    """A login that can read off the allow-list, write, or create, by any route is refused.

    A scratch login that reads through the MCP reader role gets ``()`` first. Then one
    setup is applied, and the check must list what it opens. A write counts on every
    table, allow-listed ones included: write on ``acl_api_keys`` mints or revives keys.

    Kills the mutants:
    - ``default-role-hides-a-reader-membership``: the check keys on ``current_user``,
      which ``ALTER ROLE <login> SET role = <reader role>`` changes at session start, so
      the whole check answers ``()``.
    - ``noinherit-member-of-a-reader``: privileges read for ``current_user`` only, which
      skips roles the login reaches by SET ROLE alone.
    - ``column-grant``: ``has_table_privilege``, which is blind to a column grant.
    - ``member-of-the-owner-after-revoke``: table owners not checked; an owner that
      revoked its own SELECT can grant it back.
    - ``createrole``, ``member-of-a-createrole-role``: CREATEROLE, which can join any
      table's owner role, not treated as reaching every table.
    - ``pg-read-all-data``: explicit grants read instead of the privilege functions,
      which miss predefined roles.
    - ``pg-execute-server-program``, ``pg-read-server-files``,
      ``pg-write-server-files``: that server role not treated as reaching every table.
    - ``pg-write-all-data``: ``pg_write_all_data`` not treated as reaching every table;
      it holds no SELECT, so only that rule lists the tables off the list.
    - ``insert-on-acl-api-keys``: writes not checked, or a write on an allow-listed
      table dropped with the allow-listed names; the login could mint a key into any
      group it reads.
    - ``column-update-on-acl-api-keys-through-a-noinherit-role``: UPDATE checked with
      ``has_table_privilege``, blind to the column grant that revives a revoked key, or
      checked for ``current_user`` only.
    - ``delete-on-documents``, ``truncate-on-setting-overrides``,
      ``trigger-on-acl-api-keys``: that privilege left out of the write check.
    - ``references-on-acl-api-keys``: REFERENCES left out, or checked with
      ``has_table_privilege``; a foreign key from the login's table pins key rows.
    - ``sequence-update``: sequence UPDATE not checked; ``setval`` to the maximum makes
      every later audit insert fail.
    - ``member-of-the-acl-api-keys-owner-after-revoke``: ownership missing from the
      write check, so the owner of an allow-listed table is never reported.
    - ``create-on-database``, ``create-on-another-schema``: CREATE not checked. The
      login could create a schema named after itself whose ``acl_api_keys`` its default
      ``search_path`` reads before ``public``'s.
    - ``owns-schema-public-after-revoke``: schema ownership not checked, so an owner
      that revoked its own CREATE, and can grant it back, is missed. The owner may
      replace any table in the schema.
    - ``database-owner-after-revoke``: database ownership not checked, likewise. The
      owner may create schemas and set every session's ``search_path``; it also owns
      ``public`` through ``pg_database_owner``.
    """
    route = _ROUTES[case]
    suffix = uuid4().hex[:12]
    names = {
        "login": f"mcp_probe_{suffix}",
        "role": f"mcp_probe_role_{suffix}",
        "database": str(acl_postgres_url.database),
    }
    await _owner_execute(
        acl_postgres_url, f"CREATE ROLE {names['login']} NOLOGIN IN ROLE {MCP_READER_ROLE}"
    )
    try:
        tables = await _public_tables(acl_postgres_url)
        async with _engine(await acl_login_url(names["login"])) as probe:
            before = await tables_beyond_reader_grants(probe)
            for statement in route.statements:
                await _owner_execute(acl_postgres_url, statement.format(**names))
            after = await tables_beyond_reader_grants(probe)
    finally:
        await _drop_scratch_roles(acl_postgres_url, names["login"], names["role"])

    assert (before.login, before.beyond) == (names["login"], ())
    assert after.beyond == _expected(route, names, tables)
