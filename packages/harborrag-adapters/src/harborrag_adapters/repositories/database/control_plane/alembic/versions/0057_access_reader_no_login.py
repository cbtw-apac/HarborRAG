"""Take the login away from an access reader role that already had one.

``harborrag_access_read`` only holds grants; ``harborrag_search`` is the login that reads
through it. 0053 creates the reader role with NOLOGIN, but keeps the LOGIN of a role that
existed before. Such a login has no read-only default and appears in no setup guide. This
revision sets NOLOGIN on that role and on no other. A missing role stays missing, and a
role without a login is not altered. SQLite has no roles, so nothing runs there.

A deployment may sign in as the reader role on purpose, and would lose its permission
lookups. So the upgrade stops, changes nothing and says what to run while
``harborrag_search`` cannot log in, or while any session on the server is signed in as the
reader role. A deployment whose services are stopped, and that has both logins, cannot be
told apart from a leftover login; the upgrade guide asks for that check first. NOLOGIN
keeps the role's password, so ``ALTER ROLE harborrag_access_read LOGIN`` undoes it.

The migrating role needs CREATEROLE, and on Postgres 16 and later also the ADMIN OPTION
on the reader role, only when the role has a login to take away. Without them the upgrade
stops with the command a superuser runs.

Revision ID: 0057
Revises: 0056

Phase: contract
Reversible: yes; the downgrade changes nothing, because 0056 works with either attribute
            and nothing records whether this revision took a login away
Touches: role harborrag_access_read (LOGIN), which every database of the server shares;
         no table and no rows
Locks: catalog only; ALTER ROLE updates one entry, with lock_timeout 5s
Deploy: before the application release
"""

from __future__ import annotations

from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"

_REMOVE_READER_LOGIN = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_roles
        WHERE rolname = 'harborrag_access_read' AND rolcanlogin
    ) THEN
        RETURN;
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_roles WHERE rolname = 'harborrag_search' AND rolcanlogin
    ) OR EXISTS (
        SELECT FROM pg_catalog.pg_stat_activity WHERE usename = 'harborrag_access_read'
    ) THEN
        RAISE EXCEPTION 'harborrag_access_read can log in, and a deployment may be using it'
            USING HINT = 'Give harborrag_search a login and a password, name harborrag_search '
                'in HARBORRAG_ACCESS_DB_URL of every process and restart it, run '
                'ALTER ROLE harborrag_access_read NOLOGIN, then apply the migrations again.';
    END IF;
    BEGIN
        ALTER ROLE harborrag_access_read NOLOGIN;
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE EXCEPTION 'the migrating role may not take the login from harborrag_access_read'
            USING HINT = 'As a superuser, run ALTER ROLE harborrag_access_read NOLOGIN; '
                'then apply the migrations again.';
    END;
END
$$
"""


def upgrade() -> None:
    """Set NOLOGIN on the reader role, or stop while its login may be in use."""
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(_LOCK_TIMEOUT)
    op.execute(_REMOVE_READER_LOGIN)


def downgrade() -> None:
    """Leave the reader role as it is; 0056 works with and without its login."""
