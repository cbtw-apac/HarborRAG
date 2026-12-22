"""Stop the upgrade while the access reader role can log in.

``harborrag_access_read`` only holds grants; ``harborrag_search`` is the login that reads
through it. 0053 creates the reader role with NOLOGIN, but keeps the LOGIN of a role that
existed before. Such a login has no read-only default and appears in no setup guide.

A deployment may sign in as the reader role on purpose, and would lose its permission
lookups without that login. Services are stopped during an upgrade, so the database cannot
tell a login in use from a leftover one. This revision therefore changes no role. While the
reader role can log in, the upgrade stops and its hint says what to check and run. A missing
role stays missing. SQLite has no roles, so nothing runs there.

Any role that may run migrations can run this one, because every role reads pg_roles.

Revision ID: 0057
Revises: 0056

Phase: contract
Reversible: yes; the upgrade changes nothing, so the downgrade has nothing to undo
Touches: nothing; it reads whether role harborrag_access_read, which every database of the
         server shares, can log in
Locks: none
Deploy: before the application release
"""

from __future__ import annotations

from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None

_REFUSE_READER_LOGIN = """
DO $$
BEGIN
    IF EXISTS (
        SELECT FROM pg_catalog.pg_roles
        WHERE rolname = 'harborrag_access_read' AND rolcanlogin
    ) THEN
        RAISE EXCEPTION 'harborrag_access_read can log in, but only harborrag_search may'
            USING HINT = 'Make sure that HARBORRAG_ACCESS_DB_URL of every process names '
                'harborrag_search, which needs a login and a password. Then run '
                'ALTER ROLE harborrag_access_read NOLOGIN and apply the migrations again.';
    END IF;
END
$$
"""


def upgrade() -> None:
    """Stop while the reader role can log in; change nothing either way."""
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(_REFUSE_READER_LOGIN)


def downgrade() -> None:
    """Do nothing, because the upgrade changed nothing."""
