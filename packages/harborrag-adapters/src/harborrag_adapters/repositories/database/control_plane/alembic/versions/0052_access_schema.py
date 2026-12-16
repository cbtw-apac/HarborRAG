"""Add the access-control tables, their checks, the audit log and the document labels.

The database refuses an invalid or cross-tenant access row whatever code writes it.
Every reference to a user, group, project or source carries ``tenant_id`` in a
composite foreign key, RESTRICT and MATCH SIMPLE, so a NULL project or source skips its
key and a named one must exist in the same tenant, a source under the named project.
``projects`` and ``sources`` gain the unique keys those foreign keys reference. A
source must sit in a project of its own tenant. ``documents`` gains nullable
``project_id`` and ``source_id`` labels whose key names a source of the document's
project and tenant, so a labelled document also blocks deleting its source; a check
refuses a source label without a project label, which MATCH SIMPLE would let skip the
key. Checks fix the grant roles and shapes and the API key formats; on SQLite the key
format checks also compare the text and byte lengths, because ``length`` and GLOB stop
at an embedded NUL. No two API keys share a secret hash. A group holds one grant per
tenant, project or source whatever its role, and an ALL grant counts as a grant on the
group's own tenant. Triggers that exist only here, not in the models, refuse UPDATE and
DELETE on ``acl_audit_log``. On PostgreSQL they also
refuse TRUNCATE. On SQLite they also refuse an insert that reuses an existing
``audit_id``, because ``INSERT OR REPLACE`` deletes the old row without firing delete
triggers. The revision runs in one transaction, with no concurrent index build, so a
failure leaves nothing half-applied.

On PostgreSQL the two keys on existing rows are added NOT VALID: they check every new
or changed row and every delete of a referenced row, but skip the existing rows.
Migration 0057, held for the release after 2.1.0, validates them. The label check on
documents is added NOT VALID too, so it scans no rows under the lock; its columns are
new and NULL in every existing row, which it accepts.

Revision ID: 0052
Revises: 0051

Phase: expand
Reversible: yes; the downgrade drops the seven tables and every row in them, the audit
            log included, then the label columns of documents with any values a later
            backfill wrote, then deletes the sources rows of connections deleted without
            purge, which code at 0051 would read as live, then drops the keys on sources
            and projects
Touches: tenants, acl_users, acl_groups, acl_group_memberships, acl_grants, acl_api_keys,
         acl_audit_log (new, empty); one unique key each on projects and sources, one
         foreign key on sources; two nullable columns, one foreign key and one check on
         documents
Locks: lock_timeout 5s first on PostgreSQL; ACCESS EXCLUSIVE on projects and sources
       while their unique indexes build, and briefly on documents for the metadata-only
       column adds, held until the revision commits; the NOT VALID foreign keys take
       SHARE ROW EXCLUSIVE on documents, sources and projects without scanning rows,
       and the NOT VALID check scans no rows either;
       SQLite copies projects, sources and documents in batch mode. The downgrade's
       DELETE of the deleted connections takes row locks on those sources rows, under
       the same lock_timeout
Deploy: before the application release
"""

from __future__ import annotations

from typing import NamedTuple

import sqlalchemy as sa
from alembic import op
from alembic.operations import BatchOperations
from sqlalchemy.dialects.postgresql import JSONB

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None

_TZDT = sa.DateTime(timezone=True)
_JSONB = sa.JSON().with_variant(JSONB(), "postgresql")
_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"

_PARENT_UNIQUE_KEYS = (
    ("projects", "uq_projects_id_tenant", ("id", "tenant_id")),
    ("sources", "uq_sources_id_project_tenant", ("id", "project_id", "tenant_id")),
)


class _ForeignKey(NamedTuple):
    """A composite foreign key this revision adds to a table that already holds rows.

    Attributes:
        table: Table that holds the key.
        name: Constraint name, which migration 0057 validates.
        columns: Columns of ``table``, in the order of ``referent_columns``.
        referent: Table the key references.
        referent_columns: Unique columns of ``referent``.
    """

    table: str
    name: str
    columns: tuple[str, ...]
    referent: str
    referent_columns: tuple[str, ...]


_SOURCE_PROJECT_KEY = _ForeignKey(
    "sources",
    "fk_sources_project_tenant",
    ("project_id", "tenant_id"),
    "projects",
    ("id", "tenant_id"),
)
_DOCUMENT_LABELS_KEY = _ForeignKey(
    "documents",
    "fk_documents_source_labels",
    ("source_id", "project_id", "tenant_id"),
    "sources",
    ("id", "project_id", "tenant_id"),
)
_LABEL_COLUMNS = ("project_id", "source_id")
_LABEL_CHECK_NAME = "ck_documents_source_names_project"
_LABEL_CHECK = "source_id IS NULL OR project_id IS NOT NULL"

_TABLES_DROP_ORDER = (
    "acl_audit_log",
    "acl_api_keys",
    "acl_grants",
    "acl_group_memberships",
    "acl_groups",
    "acl_users",
    "tenants",
)

_PG_REJECT_FUNCTION = """
CREATE FUNCTION acl_audit_log_reject() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'acl_audit_log is append-only' USING ERRCODE = '42501';
END
$$
"""

_PG_AUDIT_TRIGGERS = (
    "CREATE TRIGGER trg_acl_audit_log_append_only BEFORE UPDATE OR DELETE ON acl_audit_log "
    "FOR EACH ROW EXECUTE FUNCTION acl_audit_log_reject()",
    "CREATE TRIGGER trg_acl_audit_log_no_truncate BEFORE TRUNCATE ON acl_audit_log "
    "FOR EACH STATEMENT EXECUTE FUNCTION acl_audit_log_reject()",
)

_SQLITE_AUDIT_TRIGGERS = (
    "CREATE TRIGGER trg_acl_audit_log_no_update BEFORE UPDATE ON acl_audit_log "
    "BEGIN SELECT RAISE(ABORT, 'acl_audit_log is append-only'); END",
    "CREATE TRIGGER trg_acl_audit_log_no_delete BEFORE DELETE ON acl_audit_log "
    "BEGIN SELECT RAISE(ABORT, 'acl_audit_log is append-only'); END",
    "CREATE TRIGGER trg_acl_audit_log_no_replace BEFORE INSERT ON acl_audit_log "
    "WHEN EXISTS (SELECT 1 FROM acl_audit_log WHERE audit_id = NEW.audit_id) "
    "BEGIN SELECT RAISE(ABORT, 'acl_audit_log is append-only'); END",
)


def _on_postgres() -> bool:
    """Whether the migration runs against Postgres, online or as emitted SQL."""
    return op.get_context().dialect.name == "postgresql"


def _key_format_checks() -> tuple[sa.CheckConstraint, ...]:
    """Return the lowercase-hex checks on key_id and secret_hash for this dialect."""
    if _on_postgres():
        key_id_check = "key_id ~ '^[0-9a-f]{24}$'"
        hash_check = "secret_hash ~ '^[0-9a-f]{64}$'"
    else:
        key_id_check = (
            "length(key_id) = 24 AND length(CAST(key_id AS BLOB)) = 24 "
            "AND key_id NOT GLOB '*[^0-9a-f]*'"
        )
        hash_check = (
            "length(secret_hash) = 64 AND length(CAST(secret_hash AS BLOB)) = 64 "
            "AND secret_hash NOT GLOB '*[^0-9a-f]*'"
        )
    return (
        sa.CheckConstraint(key_id_check, name="ck_acl_api_keys_key_id"),
        sa.CheckConstraint(hash_check, name="ck_acl_api_keys_hash"),
    )


def _add_parent_unique_keys() -> None:
    """Make the columns the access foreign keys reference unique on projects and sources."""
    for table_name, name, columns in _PARENT_UNIQUE_KEYS:
        with op.batch_alter_table(table_name) as batch:
            batch.create_unique_constraint(name, list(columns))


def _drop_parent_unique_keys() -> None:
    """Drop the unique keys on projects and sources."""
    for table_name, name, _columns in reversed(_PARENT_UNIQUE_KEYS):
        with op.batch_alter_table(table_name) as batch:
            batch.drop_constraint(name, type_="unique")


def _not_valid_ddl(key: _ForeignKey) -> str:
    """Return the PostgreSQL statement that adds ``key`` without checking existing rows."""
    return (
        f"ALTER TABLE {key.table} ADD CONSTRAINT {key.name} "
        f"FOREIGN KEY ({', '.join(key.columns)}) "
        f"REFERENCES {key.referent} ({', '.join(key.referent_columns)}) NOT VALID"
    )


def _create_in_batch(batch: BatchOperations, key: _ForeignKey) -> None:
    """Add ``key`` to the SQLite table that ``batch`` copies."""
    batch.create_foreign_key(key.name, key.referent, list(key.columns), list(key.referent_columns))


def _label_column(name: str) -> sa.Column[str]:
    """Return one nullable label column of documents."""
    return sa.Column(name, sa.Text(), nullable=True)


def _add_label_keys() -> None:
    """Put each source in a project of its tenant, and label documents with their source."""
    if _on_postgres():
        for name in _LABEL_COLUMNS:
            op.add_column("documents", _label_column(name))
        for key in (_SOURCE_PROJECT_KEY, _DOCUMENT_LABELS_KEY):
            op.execute(_not_valid_ddl(key))
        op.execute(
            f"ALTER TABLE documents ADD CONSTRAINT {_LABEL_CHECK_NAME} "
            f"CHECK ({_LABEL_CHECK}) NOT VALID"
        )
        return
    with op.batch_alter_table("sources") as batch:
        _create_in_batch(batch, _SOURCE_PROJECT_KEY)
    with op.batch_alter_table("documents") as batch:
        for name in _LABEL_COLUMNS:
            batch.add_column(_label_column(name))
        _create_in_batch(batch, _DOCUMENT_LABELS_KEY)
        batch.create_check_constraint(_LABEL_CHECK_NAME, _LABEL_CHECK)


def _drop_label_keys() -> None:
    """Drop the document labels with their values, then the source-to-project key."""
    with op.batch_alter_table("documents") as batch:
        batch.drop_constraint(_LABEL_CHECK_NAME, type_="check")
        batch.drop_constraint(_DOCUMENT_LABELS_KEY.name, type_="foreignkey")
        for name in _LABEL_COLUMNS:
            batch.drop_column(name)
    with op.batch_alter_table("sources") as batch:
        batch.drop_constraint(_SOURCE_PROJECT_KEY.name, type_="foreignkey")


def _delete_hidden_connections() -> None:
    """Delete the rows of connections deleted without purge, as code at 0051 did.

    Code at 0051 has no ``deleted`` status. It would list these rows as live
    connections, and its API cannot return their status.
    """
    op.execute("DELETE FROM sources WHERE status = 'deleted'")


def _create_people() -> None:
    """Create tenants, users, groups and memberships."""
    op.create_table(
        "tenants",
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", name="pk_tenants"),
        sa.CheckConstraint("tenant_id <> '*'", name="ck_tenants_concrete"),
    )
    op.create_table(
        "acl_users",
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("display_name", sa.String(256), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name="pk_acl_users"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.tenant_id"], name="fk_acl_users_tenant"),
        sa.UniqueConstraint("user_id", "tenant_id", name="uq_acl_users_user_tenant"),
    )
    op.create_index(
        "uq_acl_users_tenant_email",
        "acl_users",
        ["tenant_id", sa.text("lower(email)")],
        unique=True,
    )
    op.create_table(
        "acl_groups",
        sa.Column("group_id", sa.String(64), nullable=False),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("group_id", name="pk_acl_groups"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.tenant_id"], name="fk_acl_groups_tenant"),
        sa.UniqueConstraint("group_id", "tenant_id", name="uq_acl_groups_group_tenant"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_acl_groups_tenant_name"),
    )
    op.create_table(
        "acl_group_memberships",
        sa.Column("group_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("group_id", "user_id", name="pk_acl_group_memberships"),
        sa.ForeignKeyConstraint(
            ["group_id", "tenant_id"],
            ["acl_groups.group_id", "acl_groups.tenant_id"],
            name="fk_acl_group_memberships_group",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "tenant_id"],
            ["acl_users.user_id", "acl_users.tenant_id"],
            name="fk_acl_group_memberships_user",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_acl_group_memberships_user", "acl_group_memberships", ["user_id"])


def _create_grants() -> None:
    """Create acl_grants, its target checks and its one-grant-per-target index."""
    op.create_table(
        "acl_grants",
        sa.Column("grant_id", sa.String(64), nullable=False),
        sa.Column("group_id", sa.String(64), nullable=False),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("project_id", sa.Text(), nullable=True),
        sa.Column("source_id", sa.Text(), nullable=True),
        sa.Column("all_tenants", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("grant_id", name="pk_acl_grants"),
        sa.ForeignKeyConstraint(
            ["group_id", "tenant_id"],
            ["acl_groups.group_id", "acl_groups.tenant_id"],
            name="fk_acl_grants_group",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "tenant_id"],
            ["projects.id", "projects.tenant_id"],
            name="fk_acl_grants_project",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_id", "project_id", "tenant_id"],
            ["sources.id", "sources.project_id", "sources.tenant_id"],
            name="fk_acl_grants_source",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("role IN ('reader', 'ingestor', 'admin')", name="ck_acl_grants_role"),
        sa.CheckConstraint(
            "source_id IS NULL OR project_id IS NOT NULL",
            name="ck_acl_grants_source_names_project",
        ),
        sa.CheckConstraint(
            "NOT all_tenants OR (project_id IS NULL AND source_id IS NULL)",
            name="ck_acl_grants_all_tenants_shape",
        ),
    )
    op.create_index("ix_acl_grants_group", "acl_grants", ["group_id"])
    op.create_index("ix_acl_grants_target", "acl_grants", ["tenant_id", "project_id", "source_id"])
    op.create_index(
        "uq_acl_grants_target",
        "acl_grants",
        [
            "group_id",
            "tenant_id",
            sa.text("coalesce(project_id, '')"),
            sa.text("coalesce(source_id, '')"),
        ],
        unique=True,
    )


def _create_api_keys() -> None:
    """Create acl_api_keys, owned by exactly one user or one group of the key's tenant."""
    op.create_table(
        "acl_api_keys",
        sa.Column("key_id", sa.String(24), nullable=False),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=True),
        sa.Column("group_id", sa.String(64), nullable=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("secret_hash", sa.String(64), nullable=False),
        sa.Column("environment", sa.String(16), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("expires_at", _TZDT, nullable=False),
        sa.Column("revoked_at", _TZDT, nullable=True),
        sa.Column("revoked_by", sa.Text(), nullable=True),
        sa.Column("revocation_reason", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("key_id", name="pk_acl_api_keys"),
        *_key_format_checks(),
        sa.CheckConstraint("environment IN ('dev', 'staging', 'prod')", name="ck_acl_api_keys_env"),
        sa.CheckConstraint("expires_at > created_at", name="ck_acl_api_keys_expiry"),
        sa.CheckConstraint("tenant_id <> '*'", name="ck_acl_api_keys_tenant"),
        sa.CheckConstraint(
            "(user_id IS NULL) <> (group_id IS NULL)", name="ck_acl_api_keys_one_owner"
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "tenant_id"],
            ["acl_users.user_id", "acl_users.tenant_id"],
            name="fk_acl_api_keys_user",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["group_id", "tenant_id"],
            ["acl_groups.group_id", "acl_groups.tenant_id"],
            name="fk_acl_api_keys_group",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_acl_api_keys_user", "acl_api_keys", ["user_id"])
    op.create_index("ix_acl_api_keys_group", "acl_api_keys", ["group_id"])
    op.create_index("uq_acl_api_keys_secret_hash", "acl_api_keys", ["secret_hash"], unique=True)


def _create_audit_log() -> None:
    """Create acl_audit_log and the triggers that refuse changing or removing its rows."""
    op.create_table(
        "acl_audit_log",
        sa.Column(
            "audit_id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        sa.Column("occurred_at", _TZDT, nullable=False),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("actor", sa.String(160), nullable=False),
        sa.Column("actor_key_id", sa.String(24), nullable=True),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("target_kind", sa.String(16), nullable=False),
        sa.Column("target_id", sa.String(160), nullable=False),
        sa.Column("details", _JSONB, nullable=False),
        sa.PrimaryKeyConstraint("audit_id", name="pk_acl_audit_log"),
    )
    op.create_index("ix_acl_audit_log_tenant_time", "acl_audit_log", ["tenant_id", "occurred_at"])
    triggers: tuple[str, ...]
    if _on_postgres():
        op.execute(_PG_REJECT_FUNCTION)
        triggers = _PG_AUDIT_TRIGGERS
    else:
        triggers = _SQLITE_AUDIT_TRIGGERS
    for trigger in triggers:
        op.execute(trigger)


def upgrade() -> None:
    """Create the keys and labels the access rules rest on, then the access tables."""
    if _on_postgres():
        op.execute(_LOCK_TIMEOUT)
    _add_parent_unique_keys()
    _add_label_keys()
    _create_people()
    _create_grants()
    _create_api_keys()
    _create_audit_log()


def downgrade() -> None:
    """Drop the access tables and labels, delete hidden connections, then drop the keys."""
    if _on_postgres():
        op.execute(_LOCK_TIMEOUT)
    for table_name in _TABLES_DROP_ORDER:
        op.drop_table(table_name)
    if _on_postgres():
        op.execute("DROP FUNCTION acl_audit_log_reject()")
    _drop_label_keys()
    _delete_hidden_connections()
    _drop_parent_unique_keys()
