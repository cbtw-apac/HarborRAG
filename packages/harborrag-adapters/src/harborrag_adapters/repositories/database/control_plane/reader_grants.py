"""Tables the MCP server's Postgres login may read, and the query that checks its grants.

``MCP_READER_TABLES`` is the exact set of tables the reader tools, the settings
provider and the tenant directory query. ``acl_api_keys`` is read by none of them and
stays only until the cleanup revision revokes it. Migrations never import the set:
migration 0051 granted the first list, 0055 swapped ``mcp_api_keys`` for
``acl_api_keys``, and a test keeps 0051's list, changed by each later revision's
frozen lists, equal to this one. A table joins the set only with a revision that grants
it. The check also counts a login that may write to any table, the allow-listed ones
included, because a write to ``acl_api_keys`` mints or revives a key, and a login that
may create in the database or in a schema, where it could shadow the tables the server
reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from harborrag_core.contracts.errors import HarborUnavailableError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

MCP_READER_LOGIN = "harborrag_mcp"
"""The MCP server's Postgres login; the migrations create it without a password."""

MCP_READER_TABLES: frozenset[str] = frozenset(
    {
        "acl_api_keys",
        "document_versions",
        "documents",
        "projection_manifests",
        "setting_overrides",
        "setting_revisions",
        "source_scans",
        "source_scopes",
        "summary_bindings",
        "summary_scopes",
        "topology_accepted",
        "topology_assertions",
        "topology_build_documents",
        "topology_build_permissions",
        "topology_derived_artifacts",
        "topology_indexing_configs",
        "topology_mentions",
        "topology_permission_grants",
        "topology_permission_snapshots",
        "topology_policies",
    }
)
"""Public tables the MCP login may read; every other table stays closed to it."""

_EVERY_TABLE_ROLES = (
    "pg_execute_server_program",
    "pg_read_server_files",
    "pg_write_all_data",
    "pg_write_server_files",
)
"""Predefined roles whose members reach every table.

The server-file and server-program roles reach superuser-level access from SQL, and
``pg_write_all_data`` writes every table.
"""

_SESSION_LOGIN = sa.text("SELECT session_user")

_REACHED_OBJECTS = sa.text(
    """
    WITH member_roles AS (
        SELECT r.oid, r.rolname, r.rolsuper, r.rolcreaterole
        FROM pg_catalog.pg_roles AS r
        WHERE pg_has_role(session_user, r.oid, 'MEMBER')
    ),
    reaches_every_table AS (
        SELECT EXISTS (
            SELECT FROM member_roles AS r
            WHERE r.rolsuper
               OR r.rolcreaterole
               OR r.rolname IN :every_table_roles
        ) AS reached
    ),
    public_tables AS (
        SELECT c.oid, c.relname::text AS relname, c.relowner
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
    )
    SELECT found.name
    FROM (
        SELECT 0 AS rank, t.relname AS name
        FROM public_tables AS t, reaches_every_table AS every
        WHERE every.reached
           OR pg_has_role(session_user, t.relowner, 'MEMBER')
           OR EXISTS (
               SELECT FROM member_roles AS r
               WHERE has_any_column_privilege(r.oid, t.oid, 'SELECT')
           )
        UNION ALL
        SELECT 1, 'write ' || t.relname
        FROM public_tables AS t, reaches_every_table AS every
        WHERE every.reached
           OR pg_has_role(session_user, t.relowner, 'MEMBER')
           OR EXISTS (
               SELECT FROM member_roles AS r
               WHERE has_any_column_privilege(r.oid, t.oid, 'INSERT')
                  OR has_any_column_privilege(r.oid, t.oid, 'UPDATE')
                  OR has_any_column_privilege(r.oid, t.oid, 'REFERENCES')
                  OR has_table_privilege(r.oid, t.oid, 'DELETE')
                  OR has_table_privilege(r.oid, t.oid, 'TRUNCATE')
                  OR has_table_privilege(r.oid, t.oid, 'TRIGGER')
                  OR EXISTS (
                      SELECT FROM pg_catalog.pg_depend AS d
                      JOIN pg_catalog.pg_class AS s ON s.oid = d.objid
                      WHERE d.classid = 'pg_catalog.pg_class'::regclass
                        AND d.refclassid = 'pg_catalog.pg_class'::regclass
                        AND d.refobjid = t.oid
                        AND d.deptype IN ('a', 'i')
                        AND CASE
                            WHEN s.relkind = 'S'
                                THEN has_sequence_privilege(r.oid, s.oid, 'UPDATE')
                            ELSE false
                        END
                  )
           )
        UNION ALL
        SELECT 2, 'database ' || d.datname
        FROM pg_catalog.pg_database AS d
        WHERE d.datname = current_database()
          AND (
              pg_has_role(session_user, d.datdba, 'MEMBER')
              OR EXISTS (
                  SELECT FROM member_roles AS r
                  WHERE has_database_privilege(r.oid, d.oid, 'CREATE')
                     OR has_database_privilege(r.oid, d.oid, 'TEMPORARY')
              )
          )
        UNION ALL
        SELECT 3, 'schema ' || n.nspname
        FROM pg_catalog.pg_namespace AS n
        WHERE NOT starts_with(n.nspname, 'pg_')
          AND n.nspname <> 'information_schema'
          AND (
              pg_has_role(session_user, n.nspowner, 'MEMBER')
              OR EXISTS (
                  SELECT FROM member_roles AS r
                  WHERE has_schema_privilege(r.oid, n.oid, 'CREATE')
              )
          )
    ) AS found
    ORDER BY found.rank, found.name COLLATE "C"
    """
).bindparams(sa.bindparam("every_table_roles", value=_EVERY_TABLE_ROLES, expanding=True))


@dataclass(frozen=True, slots=True)
class ReaderLoginReach:
    """What a control database login reaches beyond the MCP allow-list.

    Attributes:
        login: The login the session authenticated as, whatever role it switched to.
        beyond: The tables read off the allow-list in alphabetical order, then
            ``write <table>`` for each table written, then ``database <name>`` when the
            login may create in the current database, then ``schema <name>`` for each
            schema it may create in. Empty when the login only reads its allow-list.
    """

    login: str
    beyond: tuple[str, ...]


async def tables_beyond_reader_grants(engine: AsyncEngine) -> ReaderLoginReach:
    """Find what the login reads off ``MCP_READER_TABLES``, writes, or may create in.

    The check judges the login the session has, whatever its name, and leaves it to the
    caller which logins to refuse. It covers the login and every role it can SET ROLE to,
    whether or not it inherits that role's privileges, and grants to PUBLIC. It starts from
    the session user, so ``ALTER ROLE <login> SET role = <role>`` cannot hide the login's own
    memberships. A grant counts whether it covers a table or one of its columns. Every
    table counts, for reads and for writes, when one of those roles:

    - is a SUPERUSER or has CREATEROLE, because it can grant itself anything;
    - is ``pg_execute_server_program``, ``pg_write_server_files`` or
      ``pg_read_server_files``, which reach superuser-level access;
    - is ``pg_write_all_data``, which writes every table.

    Otherwise a table outside the allow-list counts as read when one of those roles may
    SELECT it. Any table, the allow-listed ones included, counts as written when one of
    those roles:

    - may INSERT, UPDATE or REFERENCES it or one of its columns;
    - may DELETE, TRUNCATE or put a TRIGGER on it;
    - may UPDATE a sequence that fills one of its columns, because ``setval`` to the
      maximum makes every later insert fail.

    A table counts as both read and written when one of those roles owns it, because an
    owner can grant back any privilege it revoked from itself. The session default
    ``default_transaction_read_only`` is no barrier, since any session may turn it off.

    The login must also create nothing. With CREATE on the current database, or as its
    owner, it could create a schema named after itself, and its default ``search_path``
    would read that schema's tables before the ones in ``public``. With TEMPORARY, it
    could create a temporary table, which is read before both. CREATE on, or ownership of,
    any schema but the ``pg_`` ones and ``information_schema`` counts as
    well.

    Tables and views an extension owns, such as ``pg_stat_statements``, are not
    HarborRAG's and are left out.

    Args:
        engine: Postgres engine that connects as the login to check.

    Returns:
        The session's login and everything it reaches beyond the allow-list.

    Raises:
        HarborUnavailableError: The database cannot be reached or read.
    """
    try:
        async with engine.connect() as connection:
            login = str(await connection.scalar(_SESSION_LOGIN))
            reached = list(await connection.scalars(_REACHED_OBJECTS))
    except (SQLAlchemyError, OSError) as exc:
        raise HarborUnavailableError(
            "the control database login's table grants cannot be read"
        ) from exc
    beyond = tuple(name for name in reached if name not in MCP_READER_TABLES)
    return ReaderLoginReach(login=login, beyond=beyond)
