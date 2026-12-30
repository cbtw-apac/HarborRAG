"""Tables the permission lookups' Postgres login may read, and the check that it writes none.

``ACL_READER_TABLES`` and ``ACL_READER_COLUMNS`` mirror the grants migration 0053 gives
the read-only role. Migrations never import them: a revision that changes those grants
lists its own tables and columns, and a test keeps the two equal. ``acl_users`` and
``acl_audit_log`` never join the reader's tables. The check also counts a login that
may create in the database, in its temporary schema or in another schema, where it could
shadow the access tables.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from harborrag_core.contracts.errors import HarborUnavailableError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

ACCESS_READER_ROLE = "harborrag_access_read"
"""The NOLOGIN role that holds the permission lookups' SELECT grants."""

ACCESS_SEARCH_LOGIN = "harborrag_search"
"""The search path's Postgres login; the migrations create it without a password."""

ACL_READER_TABLES: frozenset[str] = frozenset(
    {
        "acl_api_keys",
        "acl_group_memberships",
        "acl_grants",
        "acl_groups",
        "documents",
        "projects",
        "sources",
        "tenants",
    }
)
"""Public tables the reader role may SELECT from; some only in the columns listed below."""

ACL_READER_COLUMNS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "documents": frozenset(
            {"active_document_version_id", "document_id", "project_id", "source_id", "tenant_id"}
        ),
        "projects": frozenset({"id", "tenant_id"}),
        "sources": frozenset({"id", "project_id", "tenant_id"}),
    }
)
"""The only columns the reader role may SELECT in these reader tables."""

ACL_TABLES: frozenset[str] = frozenset(
    {
        "acl_api_keys",
        "acl_audit_log",
        "acl_group_memberships",
        "acl_grants",
        "acl_groups",
        "acl_users",
        "tenants",
    }
)
"""Tenants and every access-control table, the users and the audit log included."""

_SERVER_ACCESS_ROLES = (
    "pg_execute_server_program",
    "pg_read_server_files",
    "pg_write_server_files",
)
"""Predefined roles whose members can reach superuser-level access from SQL."""

_WRITABLE_TABLES = sa.text(
    """
    WITH member_roles AS (
        SELECT r.oid, r.rolname, r.rolsuper, r.rolcreaterole
        FROM pg_catalog.pg_roles AS r
        WHERE pg_has_role(session_user, r.oid, 'MEMBER')
    ),
    reaches_every_table AS (
        SELECT (
            EXISTS (
                SELECT FROM member_roles AS r
                WHERE r.rolsuper
                   OR r.rolcreaterole
                   OR r.rolname IN :server_access_roles
            )
            OR EXISTS (
                SELECT FROM pg_catalog.pg_database AS d
                WHERE d.datname = current_database()
                  AND pg_has_role(session_user, d.datdba, 'MEMBER')
            )
            OR EXISTS (
                SELECT FROM pg_catalog.pg_namespace AS n
                WHERE n.nspname = 'public'
                  AND pg_has_role(session_user, n.nspowner, 'MEMBER')
            )
        ) AS reached
    ),
    checked_tables AS (
        SELECT requested.relname, c.oid, c.relowner
        FROM unnest(CAST(:tables AS text[])) AS requested (relname)
        LEFT JOIN (
            pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_namespace AS n
              ON n.oid = c.relnamespace AND n.nspname = 'public'
        ) ON c.relname = requested.relname AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
    )
    SELECT found.name
    FROM (
        SELECT 0 AS rank, t.relname AS name
        FROM checked_tables AS t, reaches_every_table AS every
        WHERE t.oid IS NULL
           OR every.reached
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
        SELECT 1, 'database ' || d.datname
        FROM pg_catalog.pg_database AS d
        WHERE d.datname = current_database()
          AND EXISTS (
              SELECT FROM member_roles AS r
              WHERE has_database_privilege(r.oid, d.oid, 'CREATE')
                 OR has_database_privilege(r.oid, d.oid, 'TEMPORARY')
          )
        UNION ALL
        SELECT 2, 'schema ' || n.nspname
        FROM pg_catalog.pg_namespace AS n
        WHERE NOT starts_with(n.nspname, 'pg_')
          AND n.nspname <> 'information_schema'
          AND EXISTS (
              SELECT FROM member_roles AS r
              WHERE has_schema_privilege(r.oid, n.oid, 'CREATE')
          )
    ) AS found
    ORDER BY found.rank, found.name
    """
).bindparams(
    sa.bindparam("tables", value=sorted(ACL_TABLES | ACL_READER_TABLES)),
    sa.bindparam("server_access_roles", value=_SERVER_ACCESS_ROLES, expanding=True),
)


async def acl_tables_writable(engine: AsyncEngine) -> tuple[str, ...]:
    """List the access tables the login could write to or block, and where it could create.

    The check covers the login and every role it can SET ROLE to, whether or not it
    inherits that role's privileges, and grants to PUBLIC. It starts from the session
    user, so ``ALTER ROLE <login> SET role = <role>`` cannot hide the login's own
    memberships. Every table counts when one
    of those roles:

    - is a SUPERUSER or has CREATEROLE, because it can grant itself anything;
    - is ``pg_execute_server_program``, ``pg_write_server_files`` or
      ``pg_read_server_files``, which reach superuser-level access;
    - owns the current database, which may make every later session read-only;
    - owns schema ``public``, because the schema owner may drop any table in it.

    Otherwise a table counts when one of those roles:

    - owns it, because an owner can grant back any privilege it revoked from itself;
    - may INSERT, UPDATE or REFERENCES it or one of its columns; a foreign key from
      the login's own table would pin rows against the owner's DELETE;
    - may DELETE or TRUNCATE it;
    - may put a TRIGGER on it, which could refuse every later write;
    - may UPDATE a sequence that fills one of its columns, because ``setval`` to the
      maximum makes every later insert fail. Such a sequence always has its table's
      owner.

    A table the query cannot find in schema ``public`` counts too, so a wrong schema or
    database fails closed.

    The login must also create nothing. With CREATE on the current database it could
    create a schema named after itself, and its default ``search_path`` would read that
    schema's tables before the ones in ``public``. With TEMPORARY it could create a
    temporary ``acl_grants``, which every lookup by an unqualified name reads first on
    that pooled connection; PUBLIC holds TEMPORARY unless migration 0053 revoked it.
    CREATE on any schema but the ``pg_`` ones and ``information_schema`` counts as well.

    SQLite has no grants, so the answer there is empty without connecting. Any other
    dialect is read as Postgres.

    Args:
        engine: Engine that connects as the login to check; its ``dialect.name`` is read
            before connecting.

    Returns:
        The table names in alphabetical order, then ``database <name>`` when the login
        may create in the current database or its temporary schema, then
        ``schema <name>`` for each schema it may create in. Empty when the login can neither write to nor block writes to
        any table, and can create nothing.

    Raises:
        HarborUnavailableError: The database cannot be reached or read.
    """
    if engine.dialect.name == "sqlite":
        return ()
    try:
        async with engine.connect() as connection:
            writable = tuple(await connection.scalars(_WRITABLE_TABLES))
    except (SQLAlchemyError, OSError) as exc:
        raise HarborUnavailableError("the access login's grants cannot be read") from exc
    return writable
