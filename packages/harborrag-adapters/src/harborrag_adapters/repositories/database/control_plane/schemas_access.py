"""Access-control tables: tenants, users, groups, memberships, grants, API keys and audit log.

The database refuses an invalid or cross-tenant row whatever code writes it. Every
reference to a user, group, project or source carries ``tenant_id`` in a composite
foreign key, and every constraint has a fixed name that later revisions drop or validate.
Keep each name and expression equal to the migration that creates it: 0052, or 0055 for
``legacy_owner`` and its check. The audit log's append-only triggers exist only in 0052.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import conv

from harborrag_adapters.repositories.backends.sqlalchemy import UTCDateTime

from .schemas import Base, JSONVariant

MIGRATION_ONLY_CONSTRAINTS: frozenset[str] = frozenset({"fk_documents_source_labels"})


def include_in_comparison(
    object_: object,
    name: str | None,
    type_: str,
    reflected: bool,  # noqa: FBT001  # Alembic calls this hook positionally
    compare_to: object | None,
) -> bool:
    """Tell Alembic whether to compare a schema object with the models.

    Alembic passes this as ``include_object`` to autogenerate and ``compare_metadata``.
    A constraint in ``MIGRATION_ONLY_CONSTRAINTS`` joins tables of two separate
    ``MetaData`` trees, so no model declares it.

    Args:
        object_: Model or reflected schema object.
        name: Name of the object, if it has one.
        type_: Kind of object, such as ``"table"`` or ``"foreign_key_constraint"``.
        reflected: The object comes from the database rather than the models.
        compare_to: The object it is compared with, if one exists.

    Returns:
        False for a migration-only constraint, true for everything else.
    """
    del object_, type_, reflected, compare_to
    return name not in MIGRATION_ONLY_CONSTRAINTS


class TenantRow(Base):
    """tenants: one row per concrete tenant that users and groups may belong to."""

    __tablename__ = "tenants"
    __table_args__ = (sa.CheckConstraint("tenant_id <> '*'", name=conv("ck_tenants_concrete")),)

    tenant_id: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class AclUserRow(Base):
    """acl_users: a person of one tenant.

    The writer stores ``email`` lowercased. The unique index compares ``lower(email)``,
    so an address that differs only in case is still the same person.
    """

    __tablename__ = "acl_users"
    __table_args__ = (
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.tenant_id"], name="fk_acl_users_tenant"),
        sa.UniqueConstraint("user_id", "tenant_id", name="uq_acl_users_user_tenant"),
        sa.Index("uq_acl_users_tenant_email", "tenant_id", sa.text("lower(email)"), unique=True),
    )

    user_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    email: Mapped[str] = mapped_column(sa.String(320), nullable=False)
    display_name: Mapped[str] = mapped_column(sa.String(256), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_by: Mapped[str] = mapped_column(sa.Text, nullable=False)


class AclGroupRow(Base):
    """acl_groups: a named group of one tenant; grants name groups only."""

    __tablename__ = "acl_groups"
    __table_args__ = (
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.tenant_id"], name="fk_acl_groups_tenant"),
        sa.UniqueConstraint("group_id", "tenant_id", name="uq_acl_groups_group_tenant"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_acl_groups_tenant_name"),
    )

    group_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    name: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_by: Mapped[str] = mapped_column(sa.Text, nullable=False)


class AclGroupMembershipRow(Base):
    """acl_group_memberships: a user in a group, both of the row's tenant.

    Both foreign keys carry ``tenant_id`` and are RESTRICT, so a membership never spans
    two tenants and a member or group in use cannot be deleted.
    """

    __tablename__ = "acl_group_memberships"
    __table_args__ = (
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
        sa.Index("ix_acl_group_memberships_user", "user_id"),
    )

    group_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_by: Mapped[str] = mapped_column(sa.Text, nullable=False)


class AclGrantRow(Base):
    """acl_grants: a role a group holds on its tenant, one project or one source.

    The foreign keys are RESTRICT and MATCH SIMPLE: a NULL ``project_id`` or
    ``source_id`` skips its key, and a named one must exist in the grant's tenant, a
    source under the named project. A group holds at most one grant per target,
    whatever its role. ``all_tenants`` marks ALL mode, which names no project or source;
    ``uq_acl_grants_target`` leaves it out, so a group's ALL grant and a grant on its
    own tenant cannot both exist, and the admin store matches targets the same way.
    """

    __tablename__ = "acl_grants"
    __table_args__ = (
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
        sa.CheckConstraint(
            "role IN ('reader', 'ingestor', 'admin')", name=conv("ck_acl_grants_role")
        ),
        sa.CheckConstraint(
            "source_id IS NULL OR project_id IS NOT NULL",
            name=conv("ck_acl_grants_source_names_project"),
        ),
        sa.CheckConstraint(
            "NOT all_tenants OR (project_id IS NULL AND source_id IS NULL)",
            name=conv("ck_acl_grants_all_tenants_shape"),
        ),
        sa.Index("ix_acl_grants_group", "group_id"),
        sa.Index("ix_acl_grants_target", "tenant_id", "project_id", "source_id"),
        sa.Index(
            "uq_acl_grants_target",
            "group_id",
            "tenant_id",
            sa.text("coalesce(project_id, '')"),
            sa.text("coalesce(source_id, '')"),
            unique=True,
        ),
    )

    grant_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    group_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    tenant_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    project_id: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    source_id: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    all_tenants: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    role: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_by: Mapped[str] = mapped_column(sa.Text, nullable=False)


class AclApiKeyRow(Base):
    """acl_api_keys: hashed API keys, each owned by exactly one user or one group.

    The columns follow ``mcp_api_keys``, with ``user_id`` and ``group_id`` in place of
    ``owner``. A key that migration 0055 moved from ``mcp_api_keys`` keeps its old owner
    in ``legacy_owner``; every other key has none. 0055 also adds the check that keeps a
    colon out of ``legacy_owner``, so an old owner never reads as ``user:<id>`` or
    ``group:<id>``. Only the SHA-256 of a key is stored, and no two keys share it, so a
    lookup by hash finds at most one key. ``key_id`` and ``secret_hash`` must be lowercase
    hex on every dialect: PostgreSQL checks a regex, SQLite checks length plus GLOB.
    SQLite's ``length`` and GLOB stop at an embedded NUL, so its check also needs the byte
    length to match. The owner foreign keys are RESTRICT, so an owner with a key, revoked
    or not, cannot be deleted.
    """

    __tablename__ = "acl_api_keys"
    __table_args__ = (
        sa.CheckConstraint("key_id ~ '^[0-9a-f]{24}$'", name=conv("ck_acl_api_keys_key_id")).ddl_if(
            dialect="postgresql"
        ),
        sa.CheckConstraint(
            "length(key_id) = 24 AND length(CAST(key_id AS BLOB)) = 24 "
            "AND key_id NOT GLOB '*[^0-9a-f]*'",
            name=conv("ck_acl_api_keys_key_id"),
        ).ddl_if(dialect="sqlite"),
        sa.CheckConstraint(
            "secret_hash ~ '^[0-9a-f]{64}$'", name=conv("ck_acl_api_keys_hash")
        ).ddl_if(dialect="postgresql"),
        sa.CheckConstraint(
            "length(secret_hash) = 64 AND length(CAST(secret_hash AS BLOB)) = 64 "
            "AND secret_hash NOT GLOB '*[^0-9a-f]*'",
            name=conv("ck_acl_api_keys_hash"),
        ).ddl_if(dialect="sqlite"),
        sa.CheckConstraint(
            "environment IN ('dev', 'staging', 'prod')", name=conv("ck_acl_api_keys_env")
        ),
        sa.CheckConstraint("expires_at > created_at", name=conv("ck_acl_api_keys_expiry")),
        sa.CheckConstraint("tenant_id <> '*'", name=conv("ck_acl_api_keys_tenant")),
        sa.CheckConstraint(
            "(user_id IS NULL) <> (group_id IS NULL)", name=conv("ck_acl_api_keys_one_owner")
        ),
        sa.CheckConstraint(
            "legacy_owner IS NULL OR replace(legacy_owner, ':', '') = legacy_owner",
            name=conv("ck_acl_api_keys_legacy_owner_no_colon"),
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
        sa.Index("ix_acl_api_keys_user", "user_id"),
        sa.Index("ix_acl_api_keys_group", "group_id"),
        sa.Index("uq_acl_api_keys_secret_hash", "secret_hash", unique=True),
    )

    key_id: Mapped[str] = mapped_column(sa.String(24), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    user_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    group_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    name: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    secret_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    environment: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_by: Mapped[str] = mapped_column(sa.Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    revocation_reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    legacy_owner: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)


class AclAuditLogRow(Base):
    """acl_audit_log: append-only record of access changes; a higher ``audit_id`` is newer.

    It has no foreign keys, so an entry outlives the user, group, grant or key it names.
    Triggers that only migration 0052 creates refuse UPDATE and DELETE. On PostgreSQL
    they also refuse TRUNCATE. SQLite has three triggers, the third refusing an insert
    that reuses an existing ``audit_id``, as ``INSERT OR REPLACE`` does.
    """

    __tablename__ = "acl_audit_log"
    __table_args__ = (sa.Index("ix_acl_audit_log_tenant_time", "tenant_id", "occurred_at"),)

    audit_id: Mapped[int] = mapped_column(
        sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True, autoincrement=True
    )
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    tenant_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    actor: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    actor_key_id: Mapped[str | None] = mapped_column(sa.String(24), nullable=True)
    action: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    target_kind: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    target_id: Mapped[str] = mapped_column(sa.String(160), nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSONVariant, nullable=False)
