"""Give the search path a read-only Postgres login that reads only the permission tables.

The NOLOGIN role ``harborrag_access_read`` holds SELECT on the whole of tenants,
acl_groups, acl_group_memberships, acl_grants and acl_api_keys, on the ``document_id``,
``tenant_id``, ``project_id``, ``source_id`` and ``active_document_version_id`` columns
of documents, on the ``id`` and ``tenant_id`` columns of projects, on the ``id``,
``project_id`` and ``tenant_id`` columns of sources, and on nothing else. It never holds acl_users or
acl_audit_log. The login ``harborrag_search`` reads through its direct membership, granted
even when it already reached the role through another one, which the cleanup below
revokes; its sessions start read-only. Both roles are created without a password when they are
missing; the operator gives ``harborrag_search`` its LOGIN and password, as
``scripts/deployment/dev.sh mcp-access`` does for the MCP login. As in 0051, both roles
lose any SUPERUSER, CREATEDB, CREATEROLE, REPLICATION or BYPASSRLS attribute and every
default privilege that grants them future tables, and PUBLIC loses CREATE on schema
``public``. Both roles also lose every role membership but ``harborrag_search``'s in
``harborrag_access_read``, because a role they belong to could write what they may only
read. PUBLIC loses TEMPORARY on the current database: a temporary table is searched
before ``public``, so the login could otherwise shadow an access table on a pooled
connection. The tables and columns are frozen here on purpose. The access write check
keeps its own copy in ``control_plane.access_reader_grants``, and a test keeps the two
equal. SQLite has no roles, so nothing runs there.

The migrating role needs what 0051 needs: CREATEROLE when a role is missing or when the
role setting, an attribute or a membership has to change, a superuser to remove
SUPERUSER, REPLICATION or BYPASSRLS, and ownership, or membership of the owner, of each
public table on which either role holds a grant. Revoking TEMPORARY from PUBLIC needs
ownership of the database; without it Postgres only warns, and the access write check
reports the database. A default privilege or a membership the migrating role cannot
remove stops the upgrade with what to run. So does any privilege PUBLIC holds on an
access table, which the search login would share: the migration does not revoke a grant
other roles may rely on.

Revision ID: 0053
Revises: 0052

Phase: expand
Reversible: yes; the downgrade revokes the reader role's table and column grants; both
            roles, their membership and the login's setting stay, so the next upgrade
            finds them. CONNECT on the database and USAGE on schema public stay too. The
            removed role attributes, memberships and default privileges, and PUBLIC's
            CREATE on schema public and TEMPORARY on the database, are not restored
Touches: grants on tenants, acl_groups, acl_group_memberships, acl_grants, acl_api_keys,
         documents, projects and sources; roles harborrag_access_read and
         harborrag_search; no rows
Locks: catalog only; each GRANT and REVOKE updates the table's catalog entry, with
       lock_timeout 5s
Deploy: before the application release; then the operator gives harborrag_search its
        LOGIN and password
"""

from __future__ import annotations

from alembic import op

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None

_ACL_READER_TABLES = (
    "acl_api_keys",
    "acl_group_memberships",
    "acl_grants",
    "acl_groups",
    "documents",
    "projects",
    "sources",
    "tenants",
)

_ACL_READER_COLUMNS = {
    "documents": (
        "document_id",
        "tenant_id",
        "project_id",
        "source_id",
        "active_document_version_id",
    ),
    "projects": ("id", "tenant_id"),
    "sources": ("id", "project_id", "tenant_id"),
}

_ACCESS_TABLES = (
    "acl_api_keys",
    "acl_audit_log",
    "acl_group_memberships",
    "acl_grants",
    "acl_groups",
    "acl_users",
    "documents",
    "projects",
    "sources",
    "tenants",
)
"""The reader's tables, the users and the audit log: PUBLIC may hold nothing on them."""

_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"

_FOREIGN_MEMBERSHIPS = """
    FROM pg_catalog.pg_auth_members AS m
    JOIN pg_catalog.pg_roles AS granted ON granted.oid = m.roleid
    JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = m.member
    WHERE grantee.rolname = 'harborrag_access_read'
       OR (grantee.rolname = 'harborrag_search' AND granted.rolname <> 'harborrag_access_read')
"""

_CREATE_ROLES = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'harborrag_access_read') THEN
        CREATE ROLE harborrag_access_read NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'harborrag_search') THEN
        CREATE ROLE harborrag_search NOLOGIN;
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_db_role_setting AS setting
        JOIN pg_catalog.pg_roles AS role ON role.oid = setting.setrole
        WHERE role.rolname = 'harborrag_search'
          AND setting.setdatabase = 0
          AND 'default_transaction_read_only=on' = ANY (setting.setconfig)
    ) THEN
        ALTER ROLE harborrag_search SET default_transaction_read_only = on;
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_auth_members AS m
        JOIN pg_catalog.pg_roles AS granted ON granted.oid = m.roleid
        JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = m.member
        WHERE granted.rolname = 'harborrag_access_read' AND grantee.rolname = 'harborrag_search'
    ) THEN
        GRANT harborrag_access_read TO harborrag_search;
    END IF;
END
$$
"""

_RESTRICT_ROLES = f"""
DO $$
DECLARE
    member record;
    membership record;
    remaining text;
BEGIN
    FOR member IN
        SELECT rolname, concat_ws(
            ' ',
            CASE WHEN rolsuper THEN 'NOSUPERUSER' END,
            CASE WHEN rolcreatedb THEN 'NOCREATEDB' END,
            CASE WHEN rolcreaterole THEN 'NOCREATEROLE' END,
            CASE WHEN rolreplication THEN 'NOREPLICATION' END,
            CASE WHEN rolbypassrls THEN 'NOBYPASSRLS' END
        ) AS attributes
        FROM pg_catalog.pg_roles
        WHERE rolname IN ('harborrag_search', 'harborrag_access_read')
    LOOP
        IF member.attributes <> '' THEN
            EXECUTE format('ALTER ROLE %I %s', member.rolname, member.attributes);
        END IF;
    END LOOP;
    FOR membership IN SELECT granted.rolname AS granted_role, grantee.rolname AS member_role
        {_FOREIGN_MEMBERSHIPS}
    LOOP
        EXECUTE format('REVOKE %I FROM %I', membership.granted_role, membership.member_role);
    END LOOP;
    SELECT string_agg(format('%I in %I', grantee.rolname, granted.rolname), ', ')
    INTO remaining
    {_FOREIGN_MEMBERSHIPS};
    IF remaining IS NOT NULL THEN
        RAISE EXCEPTION 'the access roles still belong to other roles: %', remaining
            USING HINT = 'As a superuser, or as the role that granted it, run REVOKE <role> '
                'FROM <access role> for each; then apply the migrations again.';
    END IF;
    IF EXISTS (
        SELECT FROM pg_catalog.pg_namespace AS space, aclexplode(space.nspacl) AS item
        WHERE space.nspname = 'public' AND item.grantee = 0 AND item.privilege_type = 'CREATE'
    ) THEN
        REVOKE CREATE ON SCHEMA public FROM PUBLIC;
    END IF;
    IF EXISTS (
        SELECT FROM pg_catalog.pg_database AS d,
            aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) AS item
        WHERE d.datname = current_database()
          AND item.grantee = 0
          AND item.privilege_type = 'TEMPORARY'
    ) THEN
        EXECUTE format('REVOKE TEMPORARY ON DATABASE %I FROM PUBLIC', current_database());
    END IF;
END
$$
"""

_REMOVE_DEFAULT_PRIVILEGES = """
DO $$
DECLARE
    access_default_acl CURSOR FOR
        SELECT acl.defaclrole::regrole::text AS creator, space.nspname AS schema_name
        FROM pg_catalog.pg_default_acl AS acl
        LEFT JOIN pg_catalog.pg_namespace AS space ON space.oid = acl.defaclnamespace
        WHERE acl.defaclobjtype = 'r'
          AND EXISTS (
              SELECT FROM aclexplode(acl.defaclacl) AS item
              JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = item.grantee
              WHERE grantee.rolname IN ('harborrag_search', 'harborrag_access_read')
          );
    remaining text;
BEGIN
    FOR entry IN access_default_acl
    LOOP
        BEGIN
            IF entry.schema_name IS NULL THEN
                EXECUTE format(
                    'ALTER DEFAULT PRIVILEGES FOR ROLE %s '
                    'REVOKE ALL ON TABLES FROM harborrag_search, harborrag_access_read',
                    entry.creator
                );
            ELSE
                EXECUTE format(
                    'ALTER DEFAULT PRIVILEGES FOR ROLE %s IN SCHEMA %I '
                    'REVOKE ALL ON TABLES FROM harborrag_search, harborrag_access_read',
                    entry.creator, entry.schema_name
                );
            END IF;
        EXCEPTION WHEN insufficient_privilege THEN
            NULL;
        END;
    END LOOP;
    FOR entry IN access_default_acl
    LOOP
        remaining := concat_ws(
            '; ',
            remaining,
            'FOR ROLE ' || entry.creator || CASE
                WHEN entry.schema_name IS NULL THEN ''
                ELSE format(' IN SCHEMA %I', entry.schema_name)
            END
        );
    END LOOP;
    IF remaining IS NOT NULL THEN
        RAISE EXCEPTION 'default privileges still grant future tables to the access roles: %',
            remaining
            USING HINT = 'As a superuser or as that role, run ALTER DEFAULT PRIVILEGES <the clause> '
                'REVOKE ALL ON TABLES FROM harborrag_search, harborrag_access_read; '
                'then apply the migrations again.';
    END IF;
END
$$
"""


_ACCESS_TABLE_NAMES = ", ".join(f"'{table}'" for table in _ACCESS_TABLES)

_REFUSE_PUBLIC_TABLE_PRIVILEGES = f"""
DO $$
DECLARE
    granted text;
BEGIN
    SELECT string_agg(c.relname, ', ' ORDER BY c.relname)
    INTO granted
    FROM pg_catalog.pg_class AS c
    JOIN pg_catalog.pg_namespace AS space ON space.oid = c.relnamespace
    WHERE space.nspname = 'public'
      AND c.relname IN ({_ACCESS_TABLE_NAMES})
      AND (
          EXISTS (SELECT FROM aclexplode(c.relacl) AS item WHERE item.grantee = 0)
          OR EXISTS (
              SELECT FROM pg_catalog.pg_attribute AS a
              CROSS JOIN LATERAL aclexplode(a.attacl) AS item
              WHERE a.attrelid = c.oid AND item.grantee = 0
          )
      );
    IF granted IS NOT NULL THEN
        RAISE EXCEPTION 'PUBLIC holds privileges on access tables: %', granted
            USING HINT = 'As the owner of each table, run REVOKE ALL ON TABLE public.<table> '
                'FROM PUBLIC; then apply the migrations again.';
    END IF;
END
$$
"""


def _tables_granted_to(roles: str) -> str:
    """Return a query for the public tables on which any of ``roles`` holds a grant."""
    return f"""
        SELECT c.relname
        FROM pg_catalog.pg_class AS c
        JOIN pg_catalog.pg_namespace AS space ON space.oid = c.relnamespace
        WHERE space.nspname = 'public'
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND (
              EXISTS (
                  SELECT FROM aclexplode(c.relacl) AS item
                  JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = item.grantee
                  WHERE grantee.rolname IN ({roles})
              )
              OR EXISTS (
                  SELECT FROM pg_catalog.pg_attribute AS a
                  CROSS JOIN LATERAL aclexplode(a.attacl) AS item
                  JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = item.grantee
                  WHERE a.attrelid = c.oid AND grantee.rolname IN ({roles})
              )
          )
    """


def _grant_select(table_name: str) -> str:
    """Return the GRANT of ``table_name``, limited to its frozen columns when it has some."""
    columns = _ACL_READER_COLUMNS.get(table_name)
    column_list = f" ({', '.join(columns)})" if columns else ""
    return f"GRANT SELECT{column_list} ON TABLE public.{table_name} TO harborrag_access_read;"


_SELECT_GRANTS = "\n    ".join(_grant_select(table_name) for table_name in _ACL_READER_TABLES)

_GRANT_TABLES = f"""
DO $$
DECLARE
    table_name text;
BEGIN
    FOR table_name IN {_tables_granted_to("'harborrag_search', 'harborrag_access_read'")}
    LOOP
        EXECUTE format(
            'REVOKE ALL ON TABLE public.%I FROM harborrag_search, harborrag_access_read',
            table_name
        );
    END LOOP;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO harborrag_access_read', current_database());
    GRANT USAGE ON SCHEMA public TO harborrag_access_read;
    {_SELECT_GRANTS}
END
$$
"""

_REVOKE_TABLES = f"""
DO $$
DECLARE
    table_name text;
BEGIN
    FOR table_name IN {_tables_granted_to("'harborrag_access_read'")}
    LOOP
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM harborrag_access_read', table_name);
    END LOOP;
END
$$
"""


def _on_postgres() -> bool:
    """Whether the migration runs against Postgres, online or as emitted SQL."""
    return op.get_context().dialect.name == "postgresql"


def upgrade() -> None:
    """Create the access roles and grant the reader role exactly the mirrored tables."""
    if not _on_postgres():
        return
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REFUSE_PUBLIC_TABLE_PRIVILEGES)
    op.execute(_CREATE_ROLES)
    op.execute(_RESTRICT_ROLES)
    op.execute(_REMOVE_DEFAULT_PRIVILEGES)
    op.execute(_GRANT_TABLES)


def downgrade() -> None:
    """Revoke the reader role's table and column grants; keep both roles."""
    if not _on_postgres():
        return
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REVOKE_TABLES)
