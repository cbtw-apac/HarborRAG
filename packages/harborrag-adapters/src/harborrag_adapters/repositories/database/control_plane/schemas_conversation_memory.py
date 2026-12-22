"""Conversation and long-term-memory ORM rows.

Split out of schemas.py to keep that file under the repo's file-length gate;
these tables (conversation sessions + messages, the read-only legacy turn
table, long-term memory) form one cohesive cluster consumed by
conversation.py and memory.py respectively. schemas.py imports this module
at the bottom so every class here still registers on the shared ``Base``
metadata whenever schemas.py is imported -- required for Alembic
autogenerate and the metadata-drift test to see these tables.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from harborrag_adapters.repositories.backends.sqlalchemy import UTCDateTime

from .schemas import Base


class ConversationSessionRow(Base):
    """Persisted authenticated chat session resource.

    ``user_id`` (migration 0028) is the human who owns the conversation and
    is load-bearing in every predicate; ``principal_id`` is retained purely
    as the credential that created the session. ``updated_at`` tracks the
    last append so a conversation listing can sort by recency. ``project_id``
    (migration 0047) scopes the session for its whole life.
    """

    __tablename__ = "conversation_sessions"
    __table_args__ = (
        sa.Index(
            "ix_conversation_sessions_user_updated",
            "tenant_id",
            "user_id",
            "updated_at",
        ),
    )

    session_id: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    principal_id: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    user_id: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    title: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    title_source: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    project_id: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    next_message_seq: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, server_default="1")
    turn_lease_token: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    turn_lease_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class ConversationMessageRow(Base):
    """One persisted conversation message (user/assistant/system).

    ``seq`` is a per-session sequence assigned by the repository at append
    time; it is the ordering key, with ``created_at``/``message_id`` only as
    tie-breakers. Migration 0026 backfilled pairs from the legacy turn table
    with ``seq`` derived from the legacy row id. ``mode``, ``trace_id`` and
    ``feedback`` (migration 0047) describe an assistant answer, and
    ``access_fingerprint`` (migration 0056) the tenant scope it was made under.
    Reads are scoped by tenant, user and session, which the user-led index serves;
    the session-led index keeps a lookup or cascade by session cheap.
    """

    __tablename__ = "conversation_messages"
    __table_args__ = (
        sa.UniqueConstraint(
            "tenant_id", "user_id", "session_id", "seq", name="uq_conversation_messages_owner_seq"
        ),
        sa.Index(
            "ix_conversation_messages_user_seq",
            "tenant_id",
            "user_id",
            "session_id",
            "seq",
        ),
        sa.Index(
            "ix_conversation_messages_session_seq",
            "session_id",
            "seq",
        ),
    )

    message_id: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    principal_id: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    user_id: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    session_id: Mapped[str] = mapped_column(
        sa.ForeignKey("conversation_sessions.session_id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    token_count: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    citations_json: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    partial: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false(), nullable=False)
    mode: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    feedback: Mapped[str | None] = mapped_column(sa.String(8), nullable=True)
    access_fingerprint: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    seq: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)


class ConversationMemoryLegacyRow(Base):
    """Pre-0022 completed turns, renamed and kept read-only for one release.

    Nothing writes here any more: 0022 copied every row into
    ``conversation_messages``. The constraint and index names are the ones
    the table carried before the rename so ORM metadata matches the
    migrated database on every dialect.
    """

    __tablename__ = "conversation_memory_legacy"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["conversation_sessions.session_id"],
            name="fk_conversation_memory_session_id_conversation_sessions",
            ondelete="CASCADE",
        ),
        sa.Index(
            "ix_conversation_memory_identity_created",
            "tenant_id",
            "principal_id",
            "session_id",
            "created_at",
            "id",
        ),
    )

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    principal_id: Mapped[str] = mapped_column(sa.String(512), nullable=False)
    session_id: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    user_content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    assistant_content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class MemoryRow(Base):
    """Canonical long-term memory record, scoped by owner and ``scope``.

    ``tenant_id``/``project_id``/``user_id``/``principal_id``/``session_id``
    mirror ``MemoryOwner`` field-for-field so a query's scope
    filter can reference these columns by the same names ``visible_to``
    checks in ``harborrag_core.ports.memory`` -- the two are kept in
    agreement by construction, not by convention. The columns from ``valid_from``
    on (migration 0027) hold provenance and bitemporal validity.
    """

    __tablename__ = "memories"
    __table_args__ = (
        sa.Index(
            "ix_memories_owner",
            "tenant_id",
            "project_id",
            "principal_id",
            "session_id",
        ),
        sa.Index("ix_memories_tenant_user", "tenant_id", "user_id"),
        sa.Index("ix_memories_content_hash", "content_hash"),
    )

    memory_id: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    scope: Mapped[str] = mapped_column(sa.String(32), nullable=False, index=True)
    memory_type: Mapped[str] = mapped_column(sa.String(32), nullable=False, index=True)
    tenant_id: Mapped[str] = mapped_column(sa.String(128), nullable=False, index=True)
    project_id: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    user_id: Mapped[str | None] = mapped_column(sa.String(512), nullable=True)
    principal_id: Mapped[str | None] = mapped_column(sa.String(512), nullable=True)
    session_id: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(sa.JSON, default=dict, nullable=False)
    importance: Mapped[float] = mapped_column(sa.Float, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    valid_from: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    invalid_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    superseded_by: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    source_session_id: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
    source_message_ids_json: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    entity_ids_json: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(sa.String(128), nullable=True)
