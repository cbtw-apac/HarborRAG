"""A stored answer keeps its access fingerprint across a 0056 downgrade and upgrade.

The schema goes to head, back to 0055 and to head again; the SQL repository then writes a
question and an answer and reads both back. The SQLite run is ``contract`` and the
PostgreSQL run ``integration``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from harborrag_adapters.repositories.database.control_plane.conversation import (
    SqlConversationMemoryRepository,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.migrations import _build_config
from harborrag_core.ports.conversation import ConversationIdentity, ConversationMessage
from harborrag_core.security.canary_corpus import TENANT_A

from .conftest import SQL_WORLD_BACKENDS
from .sync_database import SyncDatabase

pytestmark = pytest.mark.acl

PREVIOUS_REVISION = "0055"
MESSAGES_TABLE = "conversation_messages"
FINGERPRINT_COLUMN = "access_fingerprint"
FINGERPRINT = "5f1c" * 16
"""A 64-character hex digest, the length of ``AccessScope.fingerprint()``."""
WRITTEN_AT = datetime(2026, 12, 8, 9, 30, tzinfo=UTC)
OWNER = ConversationIdentity(TENANT_A, "user:usr_alex", "ses_fingerprint", "usr_alex")
QUESTION = ConversationMessage("msg_question", "user", "Which runbook covers rollback?", WRITTEN_AT)
ANSWER = ConversationMessage(
    "msg_answer",
    "assistant",
    "The DEMO-2 runbook [1].",
    WRITTEN_AT,
    mode="instant",
    trace_id="0af7651916cd43dd8448eb211c80319c",
    access_fingerprint=FINGERPRINT,
)


@pytest.fixture(params=SQL_WORLD_BACKENDS)
def database_url(request: pytest.FixtureRequest, tmp_path: Path) -> sa.URL:
    """Return an empty SQLite file, or an empty database on the disposable PostgreSQL."""
    if request.param == "sqlite":
        return sa.make_url(f"sqlite+aiosqlite:///{tmp_path}/control.db")
    url: sa.URL = request.getfixturevalue("empty_database_url")
    return url


def _message_columns(database: SyncDatabase) -> set[str]:
    """Return the column names of the messages table."""
    return database.inspect(
        lambda inspector: {column["name"] for column in inspector.get_columns(MESSAGES_TABLE)}
    )


async def _write_and_read(dsn: str) -> tuple[ConversationMessage, ...]:
    """Store the question and the answer in a new session, then read the history back."""
    engine = create_control_plane_engine(dsn)
    try:
        repository = SqlConversationMemoryRepository(create_session_factory(engine))
        await repository.create(OWNER)
        await repository.append_messages(OWNER, (QUESTION, ANSWER))
        return await repository.history_page(OWNER, before_message_id=None, limit=10)
    finally:
        await engine.dispose()


def test_fingerprint_round_trip(database_url: sa.URL) -> None:
    """After head, 0055 and head again, an answer reads back with its fingerprint.

    The column is gone at 0055 and back at head; the question reads back with none.

    Mutants killed: the repository dropping ``access_fingerprint`` on write or on read,
    which reads the answer back as written before access control, so it is redacted; a
    downgrade that leaves the column.
    """
    database = SyncDatabase(database_url)
    try:
        config = _build_config(database.dsn)
        command.upgrade(config, "head")
        command.downgrade(config, PREVIOUS_REVISION)
        columns_at_previous = _message_columns(database)
        command.upgrade(config, "head")
        columns_at_head = _message_columns(database)
    finally:
        database.close()

    history = asyncio.run(_write_and_read(database.dsn))

    assert FINGERPRINT_COLUMN not in columns_at_previous
    assert FINGERPRINT_COLUMN in columns_at_head
    assert history == (ANSWER, QUESTION)
    assert [message.access_fingerprint for message in history] == [FINGERPRINT, None]
