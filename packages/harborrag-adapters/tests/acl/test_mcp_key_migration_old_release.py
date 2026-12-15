"""Migration 0055 against a release that still writes ``mcp_api_keys``, and its group names.

After 0055 nothing reads ``mcp_api_keys`` any more. A revocation that an older checkout
writes there must fail rather than report success while the key keeps working.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.exc import DBAPIError

from harborrag_core.security.api_keys import generate_key

from .conftest import POSTGRES_WORLD
from .sync_database import SyncDatabase
from .test_access_backfill_migration import _insert
from .test_mcp_key_migration import (
    ALEX,
    PREVIOUS_REVISION,
    REVISION,
    _mcp_key,
    _Migrated,
    _query,
    _revision,
)
from .test_mcp_key_migration import previous_database as previous_database

pytestmark = pytest.mark.acl

ON_POSTGRES = pytest.mark.parametrize("previous_database", [POSTGRES_WORLD], indirect=True)
MOVED = "mcp_api_keys moved to acl_api_keys"
BLOCKED_BY_ME = (
    "SELECT count(*) FROM pg_locks "
    "WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
)
WAIT_SECONDS = 3.0
"""Longest the open transaction waits for the migration to queue behind it, then it commits."""


def _revoke_old(key_id: str) -> str:
    """Return the update 2.0.1's ``auth keys revoke`` runs."""
    return (
        "UPDATE mcp_api_keys SET revoked_at = '2026-12-06 10:00:00+00', revoked_by = 'op', "
        f"revocation_reason = 'lost' WHERE key_id = '{key_id}' AND revoked_at IS NULL"
    )


def _migrate_behind(database: SyncDatabase, statement: str, migrate: Callable[[], None]) -> None:
    """Run ``migrate`` while another session holds ``statement`` written but not committed.

    The session commits once the migration waits for it, or after ``WAIT_SECONDS`` when the
    migration never does, which fails the test.
    """
    written, waited = threading.Event(), threading.Event()

    def hold(connection: sa.Connection) -> None:
        connection.execute(sa.text(statement))
        written.set()
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline and not waited.is_set():
            if connection.scalar(sa.text(BLOCKED_BY_ME)):
                waited.set()
            time.sleep(0.01)

    def run() -> None:
        session = SyncDatabase(sa.make_url(database.dsn))
        try:
            session._in_transaction(hold)
        finally:
            session.close()

    holder = threading.Thread(target=run)
    holder.start()
    try:
        assert written.wait(timeout=10)
        migrate()
    finally:
        holder.join(timeout=10)
    assert waited.is_set(), "the migration never waited for the open transaction"


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(lambda key: _revoke_old(str(key["key_id"])), id="revoke"),
        pytest.param(
            lambda key: f"DELETE FROM mcp_api_keys WHERE name = '{key['name']}'", id="delete"
        ),
    ],
)
def test_an_older_release_cannot_write_the_old_key_table(
    previous_database: _Migrated, write: Callable[[dict[str, object]], str]
) -> None:
    """The write fails and says where the keys went, so no revocation is silently lost.

    Kills the mutant: 0055 leaving the old table writable, where 2.0.1's CLI answers
    ``revoked`` and the key keeps working on 2.1.0.
    """
    database, config = previous_database
    key = _mcp_key(generate_key("dev"), ALEX)
    _insert(database, "mcp_api_keys", [key])
    command.upgrade(config, REVISION)

    with pytest.raises(DBAPIError, match=MOVED):
        database.execute(write(key))
    with pytest.raises(DBAPIError, match=MOVED):
        _insert(database, "mcp_api_keys", [_mcp_key(generate_key("dev"), ALEX, name="late")])

    assert _query(database, "SELECT count(*), count(revoked_at) FROM mcp_api_keys") == [(1, 0)]


def test_a_downgraded_database_takes_old_release_writes_again(
    previous_database: _Migrated,
) -> None:
    """Kills the mutants: the refusal left in place by the downgrade, or by a re-upgrade."""
    database, config = previous_database
    key = _mcp_key(generate_key("dev"), ALEX)
    _insert(database, "mcp_api_keys", [key])
    command.upgrade(config, REVISION)

    command.downgrade(config, PREVIOUS_REVISION)
    database.execute(_revoke_old(str(key["key_id"])))
    command.upgrade(config, REVISION)

    assert _query(database, "SELECT revoked_by FROM acl_api_keys") == [("op",)]
    with pytest.raises(DBAPIError, match=MOVED):
        database.execute(f"DELETE FROM mcp_api_keys WHERE key_id = '{key['key_id']}'")


@ON_POSTGRES
def test_a_revocation_still_open_when_the_upgrade_starts_is_moved_too(
    previous_database: _Migrated,
) -> None:
    """Kills the mutant: the keys copied without first locking the old table."""
    database, config = previous_database
    key = _mcp_key(generate_key("dev"), ALEX)
    _insert(database, "mcp_api_keys", [key])

    _migrate_behind(
        database, _revoke_old(str(key["key_id"])), lambda: command.upgrade(config, REVISION)
    )

    assert _revision(database) == REVISION
    assert _query(database, "SELECT revoked_by FROM acl_api_keys") == [("op",)]


@ON_POSTGRES
def test_a_revocation_still_open_when_the_downgrade_starts_is_carried_back(
    previous_database: _Migrated,
) -> None:
    """Kills the mutant: revocations copied back before the key table is locked."""
    database, config = previous_database
    key = _mcp_key(generate_key("dev"), ALEX)
    _insert(database, "mcp_api_keys", [key])
    command.upgrade(config, REVISION)
    revoke = _revoke_old(str(key["key_id"])).replace("mcp_api_keys", "acl_api_keys")

    _migrate_behind(database, revoke, lambda: command.downgrade(config, PREVIOUS_REVISION))

    assert _revision(database) == PREVIOUS_REVISION
    assert _query(database, "SELECT revoked_by FROM mcp_api_keys") == [("op",)]


def test_owners_that_share_their_first_124_characters_get_groups_of_their_own(
    previous_database: _Migrated,
) -> None:
    """Kills the mutant: long names only cut, so two owners clash on the unique name.

    The upgrade then stopped with a raw constraint error and no group to rename.
    """
    database, config = previous_database
    owners = [f"team-{'x' * 121}{ending}" for ending in ("aa", "bb")]
    _insert(
        database,
        "mcp_api_keys",
        [_mcp_key(generate_key("dev"), owner, name=f"key-{owner[-1]}") for owner in owners],
    )

    command.upgrade(config, REVISION)

    names = [str(name) for (name,) in _query(database, "SELECT name FROM acl_groups")]
    assert len(set(names)) == 2
    assert all(len(name) == 128 and name.startswith("mcp-team-xxx") for name in names)
    assert sorted(_query(database, "SELECT legacy_owner FROM acl_api_keys")) == sorted(
        (owner,) for owner in owners
    )


def test_a_refused_downgrade_leaves_the_old_table_closed(previous_database: _Migrated) -> None:
    """Kills the mutant: the refusal dropped before the downgrade checks that it may run.

    SQLite does not roll a dropped trigger back.
    """
    database, config = previous_database
    key = _mcp_key(generate_key("dev"), ALEX)
    _insert(database, "mcp_api_keys", [key])
    command.upgrade(config, REVISION)
    later = generate_key("dev")
    database.execute(
        "INSERT INTO acl_api_keys (key_id, tenant_id, group_id, name, secret_hash, environment, "
        f"created_at, created_by, expires_at) SELECT '{later.key_id}', tenant_id, group_id, "
        f"'later', '{later.secret_hash}', environment, created_at, 'op', expires_at "
        "FROM acl_api_keys"
    )

    with pytest.raises(RuntimeError, match="cannot be downgraded"):
        command.downgrade(config, PREVIOUS_REVISION)

    assert _revision(database) == REVISION
    with pytest.raises(DBAPIError, match=MOVED):
        database.execute(_revoke_old(str(key["key_id"])))


def test_a_short_owner_spelled_like_a_cut_name_keeps_its_name(
    previous_database: _Migrated,
) -> None:
    """The long owner's cut name then takes more of its digest, so the two stay apart.

    Kills the mutant: a cut name never compared with the names of the other owners.
    """
    database, config = previous_database
    long_owner = "user-" + "x" * 121
    cut = f"mcp-{long_owner}"[:119] + "-" + hashlib.sha256(long_owner.encode()).hexdigest()[:8]
    short_owner = cut.removeprefix("mcp-")
    _insert(
        database,
        "mcp_api_keys",
        [
            _mcp_key(generate_key("dev"), owner, name=f"key-{index}")
            for index, owner in enumerate((long_owner, short_owner))
        ],
    )

    command.upgrade(config, REVISION)

    names = dict(
        _query(
            database,
            "SELECT k.legacy_owner, g.name FROM acl_api_keys k JOIN acl_groups g "
            "ON g.group_id = k.group_id",
        )
    )
    assert names[short_owner] == cut
    assert names[long_owner] != cut
    assert len(str(names[long_owner])) == 128
