"""Baseline: the whole control-plane schema as HarborRAG 2.0.0 shipped it.

Replaces revisions 0001-0049, squashed on 2026-12-02. A fresh database is built
from this revision alone. A database a 2.0.0 build migrated is stamped "0049";
migrations.run_migrations re-stamps it to "0000" before upgrading, because its
schema already equals what this revision creates. A database stamped with any
other retired revision must first be upgraded by a 2.0.x build.

Frozen DDL: never edit this file to follow a model change. Add a new revision,
numbered from 0050 with down_revision "0000". IDs 0001-0049 belonged to the retired
history, and migrations.py treats a database stamped with one of them as pre-2.0.0.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0000"
down_revision = None
branch_labels = None
depends_on = None

_TZDT = sa.DateTime(timezone=True)


def _mcp_key_format_checks() -> tuple[sa.CheckConstraint, ...]:
    """Lowercase-hex checks: a regex on PostgreSQL, length plus GLOB on SQLite."""
    if op.get_bind().dialect.name == "postgresql":
        key_id = "key_id ~ '^[0-9a-f]{24}$'"
        secret_hash = "secret_hash ~ '^[0-9a-f]{64}$'"
    else:
        key_id = "length(key_id) = 24 AND key_id NOT GLOB '*[^0-9a-f]*'"
        secret_hash = "length(secret_hash) = 64 AND secret_hash NOT GLOB '*[^0-9a-f]*'"
    return (
        sa.CheckConstraint(key_id, name=op.f("ck_mcp_key_id")),
        sa.CheckConstraint(secret_hash, name=op.f("ck_mcp_key_hash")),
    )


def upgrade() -> None:
    """Create every control-plane and ingestion table."""
    op.create_table(
        "activity",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("verb", sa.Text(), nullable=False),
        sa.Column("entity_type", sa.Text(), nullable=False),
        sa.Column("entity_id", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_activity_created_at"), "activity", ["created_at"], unique=False)
    op.create_index(op.f("ix_activity_tenant_id"), "activity", ["tenant_id"], unique=False)
    op.create_table(
        "completion_requests",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("user_id", sa.String(length=512), nullable=False),
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=True),
        sa.Column("session_id", sa.String(length=128), nullable=True),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "user_id", "key"),
    )
    op.create_index(
        "ix_completion_requests_owner_session",
        "completion_requests",
        ["tenant_id", "user_id", "session_id"],
        unique=False,
    )
    op.create_table(
        "connection_revisions",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("source_key", sa.Text(), nullable=False),
        sa.Column(
            "snapshot_json",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column(
            "secret_refs",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "fingerprint", name=op.f("pk_connection_revisions")),
    )
    op.create_index(
        "ix_connection_revisions_source",
        "connection_revisions",
        ["tenant_id", "source_key", "created_at"],
        unique=False,
    )
    op.create_table(
        "conversation_sessions",
        sa.Column("session_id", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("principal_id", sa.String(length=512), nullable=False),
        sa.Column("user_id", sa.String(length=512), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("title_source", sa.String(length=16), nullable=True),
        sa.Column("project_id", sa.String(length=128), nullable=True),
        sa.Column("next_message_seq", sa.BigInteger(), server_default="1", nullable=False),
        sa.Column("turn_lease_token", sa.String(length=64), nullable=True),
        sa.Column("turn_lease_expires_at", _TZDT, nullable=True),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("session_id", name=op.f("pk_conversation_sessions")),
    )
    op.create_index(
        "ix_conversation_sessions_user_updated",
        "conversation_sessions",
        ["tenant_id", "user_id", "updated_at"],
        unique=False,
    )
    op.create_table(
        "graph_conflicts",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("conflict_type", sa.Text(), nullable=False),
        sa.Column("subject_node_key", sa.Text(), nullable=False),
        sa.Column("competing_node_key", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="open", nullable=False),
        sa.Column("action", sa.Text(), nullable=True),
        sa.Column("resolved_by", sa.Text(), nullable=True),
        sa.Column("detected_at", _TZDT, nullable=False),
        sa.Column("resolved_at", _TZDT, nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_graph_conflicts_tenant_detected",
        "graph_conflicts",
        ["tenant_id", "detected_at", "id"],
        unique=False,
    )
    op.create_table(
        "ingestion_failures",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("source_name", sa.Text(), nullable=False),
        sa.Column("source_type", sa.Text(), nullable=False),
        sa.Column("record_id", sa.Text(), nullable=True),
        sa.Column("chunk_id", sa.Text(), nullable=True),
        sa.Column("stage", sa.Text(), nullable=False),
        sa.Column("error_type", sa.Text(), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=False),
        sa.Column("retryable", sa.Boolean(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("first_seen_at", _TZDT, nullable=False),
        sa.Column("last_seen_at", _TZDT, nullable=False),
        sa.Column("resolved_at", _TZDT, nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_ingestion_failures_run_id"), "ingestion_failures", ["run_id"], unique=False
    )
    op.create_table(
        "job_events",
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("trace_id", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("job_id", "seq"),
    )
    op.create_table(
        "jobs",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("project_id", sa.Text(), nullable=False),
        sa.Column("job_type", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("dry_run", sa.Boolean(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("event_sequence", sa.Integer(), server_default="0", nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("visibility_deadline", _TZDT, nullable=True),
        sa.Column("enqueued_at", _TZDT, nullable=False),
        sa.Column("started_at", _TZDT, nullable=True),
        sa.Column("finished_at", _TZDT, nullable=True),
        sa.Column("documents_processed", sa.Integer(), nullable=False),
        sa.Column("chunks_created", sa.Integer(), nullable=False),
        sa.Column("errors", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_jobs_project_id"), "jobs", ["project_id"], unique=False)
    op.create_index(op.f("ix_jobs_source_id"), "jobs", ["source_id"], unique=False)
    op.create_index(op.f("ix_jobs_status"), "jobs", ["status"], unique=False)
    op.create_index(op.f("ix_jobs_tenant_id"), "jobs", ["tenant_id"], unique=False)
    op.create_table(
        "mcp_api_keys",
        sa.Column("key_id", sa.String(length=24), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("owner", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("secret_hash", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=16), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("expires_at", _TZDT, nullable=False),
        sa.Column("revoked_at", _TZDT, nullable=True),
        sa.Column("revoked_by", sa.Text(), nullable=True),
        sa.Column("revocation_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "environment IN ('dev', 'staging', 'prod')", name=op.f("ck_mcp_key_env")
        ),
        *_mcp_key_format_checks(),
        sa.CheckConstraint("tenant_id <> '*'", name=op.f("ck_mcp_api_keys_tenant")),
        sa.CheckConstraint("expires_at > created_at", name=op.f("ck_mcp_key_expiry")),
        sa.PrimaryKeyConstraint("key_id"),
    )
    op.create_index(
        "ix_mcp_api_keys_tenant_owner", "mcp_api_keys", ["tenant_id", "owner"], unique=False
    )
    op.create_table(
        "mcp_query_log",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tool", sa.Text(), nullable=False),
        sa.Column("client", sa.Text(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_mcp_query_log_created_at"), "mcp_query_log", ["created_at"], unique=False
    )
    op.create_table(
        "members",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_members_subject"), "members", ["subject"], unique=True)
    op.create_index(op.f("ix_members_tenant_id"), "members", ["tenant_id"], unique=False)
    op.create_table(
        "memories",
        sa.Column("memory_id", sa.String(length=128), nullable=False),
        sa.Column("scope", sa.String(length=32), nullable=False),
        sa.Column("memory_type", sa.String(length=32), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("project_id", sa.String(length=128), nullable=True),
        sa.Column("user_id", sa.String(length=512), nullable=True),
        sa.Column("principal_id", sa.String(length=512), nullable=True),
        sa.Column("session_id", sa.String(length=128), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("importance", sa.Float(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.Column("expires_at", _TZDT, nullable=True),
        sa.Column("valid_from", _TZDT, nullable=True),
        sa.Column("invalid_at", _TZDT, nullable=True),
        sa.Column("superseded_by", sa.String(length=128), nullable=True),
        sa.Column("source_session_id", sa.String(length=128), nullable=True),
        sa.Column("source_message_ids_json", sa.Text(), nullable=True),
        sa.Column("entity_ids_json", sa.Text(), nullable=True),
        sa.Column("content_hash", sa.String(length=128), nullable=True),
        sa.PrimaryKeyConstraint("memory_id", name=op.f("pk_memories")),
    )
    op.create_index("ix_memories_content_hash", "memories", ["content_hash"], unique=False)
    op.create_index(op.f("ix_memories_memory_type"), "memories", ["memory_type"], unique=False)
    op.create_index(
        "ix_memories_owner",
        "memories",
        ["tenant_id", "project_id", "principal_id", "session_id"],
        unique=False,
    )
    op.create_index(op.f("ix_memories_scope"), "memories", ["scope"], unique=False)
    op.create_index(op.f("ix_memories_tenant_id"), "memories", ["tenant_id"], unique=False)
    op.create_index("ix_memories_tenant_user", "memories", ["tenant_id", "user_id"], unique=False)
    op.create_table(
        "model_usage",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("user_id", sa.String(length=512), nullable=False),
        sa.Column("principal_id", sa.String(length=512), nullable=False),
        sa.Column("session_id", sa.String(length=128), nullable=True),
        sa.Column("logical_model", sa.String(length=256), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("provider_model", sa.String(length=256), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False),
        sa.Column("completion_tokens", sa.Integer(), nullable=False),
        sa.Column("total_tokens", sa.Integer(), nullable=False),
        sa.Column("estimated_cost_usd", sa.Float(), nullable=True),
        sa.Column("finish_reason", sa.String(length=64), nullable=True),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_usage")),
    )
    op.create_index(op.f("ix_model_usage_created_at"), "model_usage", ["created_at"], unique=False)
    op.create_index(op.f("ix_model_usage_tenant_id"), "model_usage", ["tenant_id"], unique=False)
    op.create_index(op.f("ix_model_usage_user_id"), "model_usage", ["user_id"], unique=False)
    op.create_table(
        "pending_control_plane_effects",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_pending_control_plane_effects_created_at"),
        "pending_control_plane_effects",
        ["created_at"],
        unique=False,
    )
    op.create_table(
        "projects",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("collection", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.Column("documents", sa.Integer(), nullable=False),
        sa.Column("chunks", sa.Integer(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("last_sync_at", _TZDT, nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_projects_tenant_id"), "projects", ["tenant_id"], unique=False)
    op.create_table(
        "providers",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("family", sa.Text(), nullable=False),
        sa.Column("config_json", sa.JSON(), nullable=False),
        sa.Column("secret_ref", sa.Text(), nullable=True),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_providers_tenant_id"), "providers", ["tenant_id"], unique=False)
    op.create_table(
        "secrets",
        sa.Column("ref", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=True),
        sa.PrimaryKeyConstraint("ref"),
    )
    op.create_index(op.f("ix_secrets_tenant_id"), "secrets", ["tenant_id"], unique=False)
    op.create_table(
        "setting_overrides",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("level", sa.String(length=300), nullable=False),
        sa.Column("setting_key", sa.String(length=128), nullable=False),
        sa.Column(
            "value_json",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.Column("updated_by", sa.String(length=256), nullable=False),
        sa.PrimaryKeyConstraint(
            "tenant_id", "level", "setting_key", name=op.f("pk_setting_overrides")
        ),
    )
    op.create_table(
        "setting_revisions",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("created_by", sa.String(length=256), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column(
            "changes_json",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('seed','import','api')", name=op.f("ck_setting_revisions_source")
        ),
        sa.CheckConstraint("revision >= 1", name=op.f("ck_setting_revisions_revision")),
        sa.PrimaryKeyConstraint("tenant_id", "revision", name=op.f("pk_setting_revisions")),
    )
    op.create_table(
        "singleton_leases",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("holder", sa.Text(), nullable=False),
        sa.Column("expires_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("name"),
    )
    op.create_table(
        "workspace_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_workspace_settings_tenant_id"), "workspace_settings", ["tenant_id"], unique=False
    )
    # 2.0.0 created this table as conversation_memory and renamed it; creating it
    # the same way keeps the PostgreSQL id sequence and PK names identical.
    op.create_table(
        "conversation_memory",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("principal_id", sa.String(length=512), nullable=False),
        sa.Column("session_id", sa.String(length=128), nullable=False),
        sa.Column("user_content", sa.Text(), nullable=False),
        sa.Column("assistant_content", sa.Text(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["conversation_sessions.session_id"],
            name="fk_conversation_memory_session_id_conversation_sessions",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_conversation_memory")),
    )
    op.create_index(
        "ix_conversation_memory_identity_created",
        "conversation_memory",
        ["tenant_id", "principal_id", "session_id", "created_at", "id"],
        unique=False,
    )
    op.rename_table("conversation_memory", "conversation_memory_legacy")
    op.create_table(
        "conversation_messages",
        sa.Column("message_id", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("principal_id", sa.String(length=512), nullable=False),
        sa.Column("user_id", sa.String(length=512), nullable=False),
        sa.Column("session_id", sa.String(length=128), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=True),
        sa.Column("citations_json", sa.Text(), nullable=True),
        sa.Column("partial", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=True),
        sa.Column("trace_id", sa.String(length=64), nullable=True),
        sa.Column("feedback", sa.String(length=8), nullable=True),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["conversation_sessions.session_id"],
            name=op.f("fk_conversation_messages_session_id_conversation_sessions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("message_id", name=op.f("pk_conversation_messages")),
        sa.UniqueConstraint(
            "tenant_id", "user_id", "session_id", "seq", name="uq_conversation_messages_owner_seq"
        ),
    )
    op.create_index(
        "ix_conversation_messages_session_seq",
        "conversation_messages",
        ["session_id", "seq"],
        unique=False,
    )
    op.create_index(
        "ix_conversation_messages_user_seq",
        "conversation_messages",
        ["tenant_id", "user_id", "session_id", "seq"],
        unique=False,
    )
    op.create_table(
        "routing_rules",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("family", sa.Text(), nullable=False),
        sa.Column("provider_id", sa.Text(), nullable=False),
        sa.Column("rule_json", sa.JSON(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.ForeignKeyConstraint(
            ["provider_id"], ["providers.id"], name=op.f("fk_routing_rules_provider_id_providers")
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "sources",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("project_id", sa.Text(), nullable=False),
        sa.Column("connection_id", sa.Text(), nullable=False),
        sa.Column("source_key", sa.Text(), nullable=False),
        sa.Column("source_type", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "credentials",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("config_json", sa.JSON(), nullable=False),
        sa.Column(
            "tuning",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("secret_refs", sa.JSON(), nullable=False),
        sa.Column("schedule", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "status_detail",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=True,
        ),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.Column("last_run_at", _TZDT, nullable=True),
        sa.Column("documents", sa.Integer(), nullable=False),
        sa.Column("chunks", sa.Integer(), nullable=False),
        sa.Column("errors", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.id"], name=op.f("fk_sources_project_id_projects")
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id", "project_id", "connection_id", name="uq_sources_connection"
        ),
        sa.UniqueConstraint("tenant_id", "source_key", name="uq_sources_source_key"),
    )
    op.create_index(op.f("ix_sources_project_id"), "sources", ["project_id"], unique=False)
    op.create_index(op.f("ix_sources_tenant_id"), "sources", ["tenant_id"], unique=False)
    op.create_table(
        "document_failures",
        sa.Column("failure_id", sa.String(length=128), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("document_version_id", sa.String(length=128), nullable=False),
        sa.Column("failed_stage", sa.String(length=64), nullable=False),
        sa.Column("failure_category", sa.String(length=64), nullable=False),
        sa.Column("retryable", sa.Boolean(), nullable=False),
        sa.Column("safe_error_code", sa.String(length=128), nullable=False),
        sa.Column("artifact_references", sa.JSON(), nullable=False),
        sa.Column("projection_manifest_reference", sa.JSON(), nullable=True),
        sa.Column("first_failure_at", _TZDT, nullable=False),
        sa.Column("last_failure_at", _TZDT, nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("failure_id"),
        sa.UniqueConstraint(
            "document_version_id",
            "failed_stage",
            "safe_error_code",
            name="uq_document_failure_identity",
        ),
    )
    op.create_index(
        op.f("ix_document_failures_document_id"), "document_failures", ["document_id"], unique=False
    )
    op.create_index(
        op.f("ix_document_failures_document_version_id"),
        "document_failures",
        ["document_version_id"],
        unique=False,
    )
    op.create_table(
        "documents",
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("connector_type", sa.String(length=32), nullable=False),
        sa.Column("connection_id", sa.String(length=255), nullable=False),
        sa.Column("source_item_id", sa.String(length=512), nullable=False),
        sa.Column("active_document_version_id", sa.String(length=128), nullable=True),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("document_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "connector_type",
            "connection_id",
            "source_item_id",
            name="uq_document_source_identity",
        ),
    )
    op.create_index(
        op.f("ix_documents_source_scope_id"), "documents", ["source_scope_id"], unique=False
    )
    op.create_index(op.f("ix_documents_tenant_id"), "documents", ["tenant_id"], unique=False)
    op.create_table(
        "ingestion_tasks",
        sa.Column("task_id", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("submitted_at", _TZDT, nullable=False),
        sa.Column("started_at", _TZDT, nullable=True),
        sa.Column("completed_at", _TZDT, nullable=True),
        sa.Column("request", sa.JSON(), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=True),
        sa.Column("request_hash", sa.String(length=64), nullable=True),
        sa.Column("event_sequence", sa.Integer(), server_default="0", nullable=False),
        sa.CheckConstraint(
            "status IN ('PENDING','RUNNING','PAUSED','COMPLETED','PARTIAL','FAILED','CANCELLED')",
            name="ck_ingestion_task_status",
        ),
        sa.CheckConstraint(
            "(idempotency_key IS NULL AND request_hash IS NULL) OR (idempotency_key IS NOT NULL AND request_hash IS NOT NULL)",
            name="ck_ingestion_task_idempotency_pair",
        ),
        sa.PrimaryKeyConstraint("task_id"),
    )
    op.create_index(
        op.f("ix_ingestion_tasks_source_scope_id"),
        "ingestion_tasks",
        ["source_scope_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_ingestion_tasks_tenant_id"), "ingestion_tasks", ["tenant_id"], unique=False
    )
    op.create_index(
        "ix_ingestion_tasks_tenant_submitted",
        "ingestion_tasks",
        ["tenant_id", "submitted_at", "task_id"],
        unique=False,
    )
    op.create_index(
        "uq_ingestion_task_idempotency_key",
        "ingestion_tasks",
        ["tenant_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_table(
        "projection_cleanup_jobs",
        sa.Column("cleanup_job_id", sa.String(length=128), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("document_version_id", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("last_error_code", sa.String(length=128), nullable=True),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.Column("completed_at", _TZDT, nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING','RUNNING','COMPLETED','FAILED','CANCELLED')",
            name="ck_projection_cleanup_status",
        ),
        sa.PrimaryKeyConstraint("cleanup_job_id"),
        sa.UniqueConstraint("document_version_id"),
    )
    op.create_index(
        op.f("ix_projection_cleanup_jobs_document_id"),
        "projection_cleanup_jobs",
        ["document_id"],
        unique=False,
    )
    op.create_table(
        "projection_manifests",
        sa.Column("document_version_id", sa.String(length=128), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("verified_at", _TZDT, nullable=True),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("document_version_id"),
    )
    op.create_index(
        op.f("ix_projection_manifests_document_id"),
        "projection_manifests",
        ["document_id"],
        unique=False,
    )
    op.create_table(
        "reindex_jobs",
        sa.Column("reindex_job_id", sa.String(length=128), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("target_processing_fingerprint", sa.String(length=128), nullable=False),
        sa.Column("connector_call_count", sa.Integer(), nullable=False),
        sa.Column("scanned_count", sa.Integer(), nullable=False),
        sa.Column("processed_count", sa.Integer(), nullable=False),
        sa.Column("published_count", sa.Integer(), nullable=False),
        sa.Column("skipped_count", sa.Integer(), nullable=False),
        sa.Column("failure_count", sa.Integer(), nullable=False),
        sa.Column("last_error_code", sa.String(length=128), nullable=True),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.Column("completed_at", _TZDT, nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING','RUNNING','COMPLETED','FAILED','CANCELLED')",
            name="ck_reindex_job_status",
        ),
        sa.CheckConstraint("connector_call_count = 0", name="ck_reindex_connector_calls_zero"),
        sa.PrimaryKeyConstraint("reindex_job_id"),
    )
    op.create_index(
        op.f("ix_reindex_jobs_document_id"), "reindex_jobs", ["document_id"], unique=False
    )
    op.create_table(
        "source_scopes",
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("connector_type", sa.String(length=32), nullable=False),
        sa.Column("connection_id", sa.String(length=255), nullable=False),
        sa.Column("configuration_fingerprint", sa.String(length=128), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("source_scope_id"),
    )
    op.create_index(
        op.f("ix_source_scopes_tenant_id"), "source_scopes", ["tenant_id"], unique=False
    )
    op.create_table(
        "summary_bindings",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("node_key", sa.String(length=512), nullable=False),
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("binding", sa.JSON(), nullable=False),
        sa.Column("node", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "node_key"),
    )
    op.create_index(
        "ix_summary_binding_scope",
        "summary_bindings",
        ["tenant_id", "source_scope_id"],
        unique=False,
    )
    op.create_table(
        "summary_cache",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("generation_key", sa.String(length=128), nullable=False),
        sa.Column("artifact_hash", sa.String(length=128), nullable=False),
        sa.Column("card", sa.JSON(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "generation_key"),
    )
    op.create_table(
        "summary_scopes",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("fence", sa.Integer(), nullable=False),
        sa.Column("policy", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("execution", sa.String(length=16), nullable=False),
        sa.Column("lease_until", _TZDT, nullable=True),
        sa.Column("dirty_since", _TZDT, nullable=True),
        sa.Column("available_at", _TZDT, nullable=True),
        sa.Column("error_code", sa.String(length=128), nullable=True),
        sa.PrimaryKeyConstraint("tenant_id", "source_scope_id"),
    )
    op.create_index(
        "ix_summary_dispatch",
        "summary_scopes",
        ["tenant_id", "execution", "available_at"],
        unique=False,
    )
    op.create_table(
        "summary_tenants",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id"),
    )
    op.create_table(
        "topology_accepted",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("document_version_id", sa.String(length=128), nullable=False),
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("build_id", sa.String(length=128), nullable=False),
        sa.Column("config_epoch", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "document_id"),
    )
    op.create_table(
        "topology_assertions",
        sa.Column("assertion_id", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("build_id", sa.String(length=128), nullable=False),
        sa.Column("subject_entity_id", sa.String(length=128), nullable=False),
        sa.Column("object_entity_id", sa.String(length=128), nullable=False),
        sa.Column("record", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("assertion_id"),
    )
    op.create_index(
        "ix_topology_assertions_build", "topology_assertions", ["build_id"], unique=False
    )
    op.create_table(
        "topology_budget_days",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("day", sa.String(length=10), nullable=False),
        sa.Column("tokens", sa.BigInteger(), nullable=False),
        sa.Column("cost_microusd", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "day"),
    )
    op.create_table(
        "topology_budget_reservations",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("reservation_id", sa.String(length=128), nullable=False),
        sa.Column("job_id", sa.String(length=128), nullable=False),
        sa.Column("fence", sa.Integer(), nullable=False),
        sa.Column("day", sa.String(length=10), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("expires_at", _TZDT, nullable=False),
        sa.Column("tokens", sa.BigInteger(), nullable=False),
        sa.Column("cost_microusd", sa.BigInteger(), nullable=False),
        sa.Column("operation_key", sa.String(length=128), nullable=True),
        sa.Column("provider_calls", sa.Integer(), nullable=False),
        sa.Column("reservation", sa.JSON(), nullable=False),
        sa.Column("request", sa.JSON(), nullable=False),
        sa.Column("settlement", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("tenant_id", "reservation_id"),
    )
    op.create_index(
        "ix_topology_budget_live",
        "topology_budget_reservations",
        ["tenant_id", "state", "expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_topology_budget_operation",
        "topology_budget_reservations",
        ["tenant_id", "operation_key", "job_id"],
        unique=False,
    )
    op.create_table(
        "topology_build_documents",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("build_id", sa.String(length=128), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("document_version_id", sa.String(length=128), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "build_id", "document_id"),
    )
    op.create_table(
        "topology_build_permissions",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("build_id", sa.String(length=128), nullable=False),
        sa.Column("resource_kind", sa.String(length=32), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.String(length=128), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "build_id", "resource_kind", "resource_id"),
    )
    op.create_table(
        "topology_builds",
        sa.Column("build_id", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("job_id", sa.String(length=128), nullable=False),
        sa.Column("fence", sa.Integer(), nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("build_id"),
    )
    op.create_table(
        "topology_checkpoints",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("job_id", sa.String(length=128), nullable=False),
        sa.Column("chunk_id", sa.String(length=256), nullable=False),
        sa.Column("input_digest", sa.String(length=128), nullable=False),
        sa.Column("extraction_fingerprint", sa.String(length=128), nullable=False),
        sa.Column("checkpoint", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "job_id", "chunk_id"),
    )
    op.create_index(
        "ix_topology_checkpoint_reuse",
        "topology_checkpoints",
        ["tenant_id", "extraction_fingerprint", "input_digest"],
        unique=False,
    )
    op.create_table(
        "topology_derived_artifacts",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("artifact_id", sa.String(length=128), nullable=False),
        sa.Column("build_id", sa.String(length=128), nullable=False),
        sa.Column("artifact_kind", sa.String(length=32), nullable=False),
        sa.Column("lineage", sa.JSON(), nullable=False),
        sa.Column("artifact", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "artifact_id"),
    )
    op.create_index(
        "ix_topology_derived_build",
        "topology_derived_artifacts",
        ["tenant_id", "build_id", "artifact_kind"],
        unique=False,
    )
    op.create_table(
        "topology_indexing_configs",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("prohibited", sa.Boolean(), nullable=False),
        sa.Column("spending_paused", sa.Boolean(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id"),
    )
    op.create_table(
        "topology_jobs",
        sa.Column("job_id", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("document_version_id", sa.String(length=128), nullable=False),
        sa.Column("policy_revision", sa.Integer(), nullable=False),
        sa.Column("fingerprint", sa.String(length=128), nullable=False),
        sa.Column("policy", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("fence", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("lease_until", _TZDT, nullable=True),
        sa.Column("error_code", sa.String(length=128), nullable=True),
        sa.Column("expected_chunks", sa.JSON(), nullable=True),
        sa.Column("config_epoch", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "permission_dependencies", sa.JSON(), server_default=sa.text("'[]'"), nullable=False
        ),
        sa.Column(
            "source_permission_revision", sa.String(length=128), server_default="", nullable=False
        ),
        sa.Column(
            "document_permission_revision", sa.String(length=128), server_default="", nullable=False
        ),
        sa.Column("available_at", _TZDT, nullable=True),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.PrimaryKeyConstraint("job_id"),
    )
    op.create_index(
        "ix_topology_jobs_dispatch", "topology_jobs", ["tenant_id", "state"], unique=False
    )
    op.create_table(
        "topology_mentions",
        sa.Column("mention_id", sa.String(length=128), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("build_id", sa.String(length=128), nullable=False),
        sa.Column("entity_id", sa.String(length=128), nullable=False),
        sa.Column("chunk_id", sa.String(length=256), nullable=False),
        sa.Column("label_key", sa.String(length=256), nullable=False),
        sa.Column("record", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("mention_id"),
    )
    op.create_index("ix_topology_mentions_build", "topology_mentions", ["build_id"], unique=False)
    op.create_index(
        "ix_topology_mentions_label", "topology_mentions", ["tenant_id", "label_key"], unique=False
    )
    op.create_table(
        "topology_permission_grants",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("resource_kind", sa.String(length=32), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column("principal_id", sa.String(length=255), nullable=False),
        sa.Column("allowed", sa.Boolean(), nullable=False),
        sa.Column("denied", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "resource_kind", "resource_id", "principal_id"),
    )
    op.create_table(
        "topology_permission_history",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("resource_kind", sa.String(length=32), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.String(length=128), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "resource_kind", "resource_id", "revision"),
    )
    op.create_table(
        "topology_permission_snapshots",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("resource_kind", sa.String(length=32), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.String(length=128), nullable=False),
        sa.Column("known", sa.Boolean(), nullable=False),
        sa.Column("processing_allowed", sa.Boolean(), nullable=False),
        sa.Column("public", sa.Boolean(), nullable=False),
        sa.Column("resolved_at", _TZDT, nullable=False),
        sa.Column("expires_at", _TZDT, nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "resource_kind", "resource_id"),
    )
    op.create_table(
        "topology_policies",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("fingerprint", sa.String(length=128), nullable=False),
        sa.Column("policy", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "source_scope_id"),
    )
    op.create_table(
        "topology_resolution_decisions",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("decision_id", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("decision", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "decision_id"),
    )
    op.create_table(
        "topology_resolution_heads",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id"),
    )
    op.create_table(
        "topology_resolution_snapshots",
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("resolution_revision", sa.String(length=128), nullable=False),
        sa.Column("mapping", sa.JSON(), nullable=False),
        sa.Column("proofs", sa.JSON(), server_default=sa.text("'{}'"), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "resolution_revision"),
    )
    op.create_table(
        "document_versions",
        sa.Column("document_version_id", sa.String(length=128), nullable=False),
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("canonical_content_hash", sa.String(length=128), nullable=False),
        sa.Column("retrieval_metadata_hash", sa.String(length=128), nullable=False),
        sa.Column("processing_fingerprint", sa.String(length=128), nullable=False),
        sa.Column("admission_change_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("raw_artifact", sa.JSON(), nullable=True),
        sa.Column("raw_metadata_artifact", sa.JSON(), nullable=True),
        sa.Column("canonical_artifact", sa.JSON(), nullable=True),
        sa.Column("chunk_artifact", sa.JSON(), nullable=True),
        sa.Column("chunk_index_artifact", sa.JSON(), nullable=True),
        sa.Column("relation_artifact", sa.JSON(), nullable=True),
        sa.Column("representation_artifact", sa.JSON(), nullable=True),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.Column("activated_at", _TZDT, nullable=True),
        sa.Column("retired_at", _TZDT, nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING','RAW_CAPTURED','CANONICAL_READY','CHUNKS_READY','REPRESENTATIONS_READY','PROJECTIONS_STAGED','VERIFIED','ACTIVE','RETIRED','FAILED','PURGING','PURGED')",
            name="ck_document_version_status",
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.document_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("document_version_id"),
    )
    op.create_index(
        "ix_document_versions_document_status",
        "document_versions",
        ["document_id", "status"],
        unique=False,
    )
    op.create_index(
        "uq_document_one_active_version",
        "document_versions",
        ["document_id"],
        unique=True,
        postgresql_where=sa.text("status = 'ACTIVE'"),
        sqlite_where=sa.text("status = 'ACTIVE'"),
    )
    op.create_table(
        "source_items",
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("source_item_id", sa.String(length=512), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("source_version", sa.String(length=255), nullable=False),
        sa.Column("binding_kind", sa.String(length=32), nullable=False),
        sa.Column("parent_source_item_id", sa.String(length=512), nullable=True),
        sa.Column("admission_change_key", sa.String(length=128), nullable=False),
        sa.Column("last_seen_scan_sequence", sa.Integer(), nullable=False),
        sa.Column("last_reconciled_scan_sequence", sa.Integer(), nullable=True),
        sa.Column("consecutive_misses", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("descriptor", sa.JSON(), nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.ForeignKeyConstraint(
            ["source_scope_id"], ["source_scopes.source_scope_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("source_scope_id", "source_item_id"),
    )
    op.create_index("ix_source_items_document_id", "source_items", ["document_id"], unique=False)
    op.create_index(
        "ix_source_items_last_seen",
        "source_items",
        ["source_scope_id", "last_seen_scan_sequence"],
        unique=False,
    )
    op.create_table(
        "source_scans",
        sa.Column("scan_id", sa.String(length=128), nullable=False),
        sa.Column("source_scope_id", sa.String(length=128), nullable=False),
        sa.Column("scan_sequence", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("started_at", _TZDT, nullable=False),
        sa.Column("completed_at", _TZDT, nullable=True),
        sa.Column("discovery_cursor", sa.JSON(), nullable=True),
        sa.Column("seen_count", sa.Integer(), nullable=False),
        sa.Column("failure_reason", sa.String(length=255), nullable=True),
        sa.CheckConstraint(
            "status IN ('STARTED','COMPLETED','FAILED','CANCELLED')", name="ck_source_scan_status"
        ),
        sa.ForeignKeyConstraint(
            ["source_scope_id"], ["source_scopes.source_scope_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("scan_id"),
        sa.UniqueConstraint("source_scope_id", "scan_sequence", name="uq_source_scan_sequence"),
    )
    op.create_index(
        "ix_source_scans_scope_status", "source_scans", ["source_scope_id", "status"], unique=False
    )
    op.create_table(
        "task_document_results",
        sa.Column("task_id", sa.String(length=128), nullable=False),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("document_version_id", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("completed_at", _TZDT, nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["ingestion_tasks.task_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("task_id", "document_id"),
    )
    op.create_index(
        "ix_task_document_results_task_status",
        "task_document_results",
        ["task_id", "status"],
        unique=False,
    )
    op.create_table(
        "task_events",
        sa.Column("task_id", sa.String(length=128), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("trace_id", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("created_at", _TZDT, nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["ingestion_tasks.task_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("task_id", "seq"),
    )
    op.create_table(
        "unresolved_source_relations",
        sa.Column("declaring_document_id", sa.String(length=128), nullable=False),
        sa.Column("target_source_item_id", sa.String(length=512), nullable=False),
        sa.Column("predicate", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=128), nullable=False),
        sa.Column("declaring_document_version_id", sa.String(length=128), nullable=False),
        sa.Column("connector_type", sa.String(length=32), nullable=False),
        sa.Column("connection_id", sa.String(length=255), nullable=False),
        sa.Column("target_connector_type", sa.String(length=32), nullable=False),
        sa.Column("relation_type", sa.String(length=64), nullable=False),
        sa.Column("updated_at", _TZDT, nullable=False),
        sa.ForeignKeyConstraint(
            ["declaring_document_id"], ["documents.document_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("declaring_document_id", "target_source_item_id", "predicate"),
    )
    op.create_index(
        "ix_unresolved_source_relations_target",
        "unresolved_source_relations",
        ["tenant_id", "target_connector_type", "target_source_item_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop every table this revision created."""
    op.drop_index("ix_unresolved_source_relations_target", table_name="unresolved_source_relations")
    op.drop_table("unresolved_source_relations")
    op.drop_table("task_events")
    op.drop_index("ix_task_document_results_task_status", table_name="task_document_results")
    op.drop_table("task_document_results")
    op.drop_index("ix_source_scans_scope_status", table_name="source_scans")
    op.drop_table("source_scans")
    op.drop_index("ix_source_items_last_seen", table_name="source_items")
    op.drop_index("ix_source_items_document_id", table_name="source_items")
    op.drop_table("source_items")
    op.drop_index(
        "uq_document_one_active_version",
        table_name="document_versions",
        postgresql_where=sa.text("status = 'ACTIVE'"),
        sqlite_where=sa.text("status = 'ACTIVE'"),
    )
    op.drop_index("ix_document_versions_document_status", table_name="document_versions")
    op.drop_table("document_versions")
    op.drop_table("topology_resolution_snapshots")
    op.drop_table("topology_resolution_heads")
    op.drop_table("topology_resolution_decisions")
    op.drop_table("topology_policies")
    op.drop_table("topology_permission_snapshots")
    op.drop_table("topology_permission_history")
    op.drop_table("topology_permission_grants")
    op.drop_index("ix_topology_mentions_label", table_name="topology_mentions")
    op.drop_index("ix_topology_mentions_build", table_name="topology_mentions")
    op.drop_table("topology_mentions")
    op.drop_index("ix_topology_jobs_dispatch", table_name="topology_jobs")
    op.drop_table("topology_jobs")
    op.drop_table("topology_indexing_configs")
    op.drop_index("ix_topology_derived_build", table_name="topology_derived_artifacts")
    op.drop_table("topology_derived_artifacts")
    op.drop_index("ix_topology_checkpoint_reuse", table_name="topology_checkpoints")
    op.drop_table("topology_checkpoints")
    op.drop_table("topology_builds")
    op.drop_table("topology_build_permissions")
    op.drop_table("topology_build_documents")
    op.drop_index("ix_topology_budget_operation", table_name="topology_budget_reservations")
    op.drop_index("ix_topology_budget_live", table_name="topology_budget_reservations")
    op.drop_table("topology_budget_reservations")
    op.drop_table("topology_budget_days")
    op.drop_index("ix_topology_assertions_build", table_name="topology_assertions")
    op.drop_table("topology_assertions")
    op.drop_table("topology_accepted")
    op.drop_table("summary_tenants")
    op.drop_index("ix_summary_dispatch", table_name="summary_scopes")
    op.drop_table("summary_scopes")
    op.drop_table("summary_cache")
    op.drop_index("ix_summary_binding_scope", table_name="summary_bindings")
    op.drop_table("summary_bindings")
    op.drop_index(op.f("ix_source_scopes_tenant_id"), table_name="source_scopes")
    op.drop_table("source_scopes")
    op.drop_index(op.f("ix_reindex_jobs_document_id"), table_name="reindex_jobs")
    op.drop_table("reindex_jobs")
    op.drop_index(op.f("ix_projection_manifests_document_id"), table_name="projection_manifests")
    op.drop_table("projection_manifests")
    op.drop_index(
        op.f("ix_projection_cleanup_jobs_document_id"), table_name="projection_cleanup_jobs"
    )
    op.drop_table("projection_cleanup_jobs")
    op.drop_index(
        "uq_ingestion_task_idempotency_key",
        table_name="ingestion_tasks",
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.drop_index("ix_ingestion_tasks_tenant_submitted", table_name="ingestion_tasks")
    op.drop_index(op.f("ix_ingestion_tasks_tenant_id"), table_name="ingestion_tasks")
    op.drop_index(op.f("ix_ingestion_tasks_source_scope_id"), table_name="ingestion_tasks")
    op.drop_table("ingestion_tasks")
    op.drop_index(op.f("ix_documents_tenant_id"), table_name="documents")
    op.drop_index(op.f("ix_documents_source_scope_id"), table_name="documents")
    op.drop_table("documents")
    op.drop_index(op.f("ix_document_failures_document_version_id"), table_name="document_failures")
    op.drop_index(op.f("ix_document_failures_document_id"), table_name="document_failures")
    op.drop_table("document_failures")
    op.drop_index(op.f("ix_sources_tenant_id"), table_name="sources")
    op.drop_index(op.f("ix_sources_project_id"), table_name="sources")
    op.drop_table("sources")
    op.drop_table("routing_rules")
    op.drop_index("ix_conversation_messages_user_seq", table_name="conversation_messages")
    op.drop_index("ix_conversation_messages_session_seq", table_name="conversation_messages")
    op.drop_table("conversation_messages")
    op.drop_index(
        "ix_conversation_memory_identity_created", table_name="conversation_memory_legacy"
    )
    op.drop_table("conversation_memory_legacy")
    op.drop_index(op.f("ix_workspace_settings_tenant_id"), table_name="workspace_settings")
    op.drop_table("workspace_settings")
    op.drop_table("singleton_leases")
    op.drop_table("setting_revisions")
    op.drop_table("setting_overrides")
    op.drop_index(op.f("ix_secrets_tenant_id"), table_name="secrets")
    op.drop_table("secrets")
    op.drop_index(op.f("ix_providers_tenant_id"), table_name="providers")
    op.drop_table("providers")
    op.drop_index(op.f("ix_projects_tenant_id"), table_name="projects")
    op.drop_table("projects")
    op.drop_index(
        op.f("ix_pending_control_plane_effects_created_at"),
        table_name="pending_control_plane_effects",
    )
    op.drop_table("pending_control_plane_effects")
    op.drop_index(op.f("ix_model_usage_user_id"), table_name="model_usage")
    op.drop_index(op.f("ix_model_usage_tenant_id"), table_name="model_usage")
    op.drop_index(op.f("ix_model_usage_created_at"), table_name="model_usage")
    op.drop_table("model_usage")
    op.drop_index("ix_memories_tenant_user", table_name="memories")
    op.drop_index(op.f("ix_memories_tenant_id"), table_name="memories")
    op.drop_index(op.f("ix_memories_scope"), table_name="memories")
    op.drop_index("ix_memories_owner", table_name="memories")
    op.drop_index(op.f("ix_memories_memory_type"), table_name="memories")
    op.drop_index("ix_memories_content_hash", table_name="memories")
    op.drop_table("memories")
    op.drop_index(op.f("ix_members_tenant_id"), table_name="members")
    op.drop_index(op.f("ix_members_subject"), table_name="members")
    op.drop_table("members")
    op.drop_index(op.f("ix_mcp_query_log_created_at"), table_name="mcp_query_log")
    op.drop_table("mcp_query_log")
    op.drop_index("ix_mcp_api_keys_tenant_owner", table_name="mcp_api_keys")
    op.drop_table("mcp_api_keys")
    op.drop_index(op.f("ix_jobs_tenant_id"), table_name="jobs")
    op.drop_index(op.f("ix_jobs_status"), table_name="jobs")
    op.drop_index(op.f("ix_jobs_source_id"), table_name="jobs")
    op.drop_index(op.f("ix_jobs_project_id"), table_name="jobs")
    op.drop_table("jobs")
    op.drop_table("job_events")
    op.drop_index(op.f("ix_ingestion_failures_run_id"), table_name="ingestion_failures")
    op.drop_table("ingestion_failures")
    op.drop_index("ix_graph_conflicts_tenant_detected", table_name="graph_conflicts")
    op.drop_table("graph_conflicts")
    op.drop_index("ix_conversation_sessions_user_updated", table_name="conversation_sessions")
    op.drop_table("conversation_sessions")
    op.drop_index("ix_connection_revisions_source", table_name="connection_revisions")
    op.drop_table("connection_revisions")
    op.drop_index("ix_completion_requests_owner_session", table_name="completion_requests")
    op.drop_table("completion_requests")
    op.drop_index(op.f("ix_activity_tenant_id"), table_name="activity")
    op.drop_index(op.f("ix_activity_created_at"), table_name="activity")
    op.drop_table("activity")
