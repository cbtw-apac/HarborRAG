"""Verify, list and revoke an API key end to end on a migrated control database."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from harborrag_adapters.repositories.database.control_plane import migrations
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.migrations import (
    _build_config,
    head_revision,
    run_migrations,
)
from harborrag_core.contracts.errors import HarborAuthError
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_admin import IssuedKey
from harborrag_core.security.grants import CallerAccess
from harborrag_engine.security import BootstrapRequest, BootstrapResult
from harborrag_runtime.composition.access import open_access_resources
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.security import access_operations, api_key_operations

pytestmark = pytest.mark.unit

TENANT = "engineering"
OPERATOR = "op@host"
BEFORE_KEYS_MOVED = "0054"
"""The revision before the one that moved every key into ``acl_api_keys``."""
HEAD = api_key_operations.KeySchemaNeed.HEAD
KEYS_MOVED = api_key_operations.KeySchemaNeed.KEYS_MOVED
UPGRADE_HINT = "start the API once"


@pytest.fixture
def settings(tmp_path: Path) -> RuntimeSettings:
    """Settings for a SQLite control database migrated to head."""
    dsn = f"sqlite+aiosqlite:///{tmp_path}/control.db"
    run_migrations(dsn)
    return RuntimeSettings(control_db_url=dsn)


async def _deliver_nowhere(issued: IssuedKey) -> None:
    """Accept the key and keep it nowhere; the tests read it from the result."""


async def _bootstrap(settings: RuntimeSettings) -> BootstrapResult:
    """Create the tenant's first admin, whose personal key the tests verify and revoke."""
    request = BootstrapRequest(
        tenant_id=TenantId(TENANT),
        email="admin.user@example.com",
        display_name="Admin User",
        operator=OPERATOR,
        key_name="admin-laptop",
        lifetime=timedelta(days=1),
    )
    return await access_operations.bootstrap_admin(settings, request, deliver=_deliver_nowhere)


async def _resolve(settings: RuntimeSettings, raw_key: str) -> CallerAccess:
    """Resolve ``raw_key`` in a new access service, as a process that just started would."""
    resources = open_access_resources(settings)
    try:
        return await resources.service.context_for_key(raw_key)
    finally:
        await resources.aclose()


@pytest.mark.acl
@pytest.mark.asyncio
async def test_key_lifecycle(settings: RuntimeSettings) -> None:
    """A bootstrap key resolves, is listed, and is refused by a new process once revoked.

    Kills: a revoked key still resolving in a new process, either because the revocation
    reports success without writing it or because the key check ignores it.
    """
    created = await _bootstrap(settings)
    key_id = str(created.key.key_id)
    owner = f"user:{created.user_id}"

    verified = await _resolve(settings, created.key.raw_key)
    listed = await api_key_operations.list_keys(settings, operator=OPERATOR, tenant_id=TENANT)
    outcome = await api_key_operations.revoke_key(
        settings, operator=OPERATOR, key_id=key_id, reason="lost"
    )

    assert (verified.caller.tenant_id, verified.caller.principal_id) == (TENANT, owner)
    assert [(key["key_id"], key["owner"], key["state"]) for key in listed] == [
        (key_id, owner, "active")
    ]
    assert all("secret" not in field for field in listed[0])
    assert outcome == "revoked"
    with pytest.raises(HarborAuthError):
        await _resolve(settings, created.key.raw_key)
    assert (await api_key_operations.list_keys(settings, operator=OPERATOR, tenant_id=TENANT))[0][
        "state"
    ] == "revoked"


@pytest.mark.asyncio
async def test_revoke_owner_covers_every_active_key(settings: RuntimeSettings) -> None:
    """Revoking an owner revokes each of its active keys once."""
    created = await _bootstrap(settings)
    owner = f"user:{created.user_id}"

    revoked = await api_key_operations.revoke_owner(
        settings, operator=OPERATOR, tenant_id=TENANT, owner=owner, reason="left"
    )
    again = await api_key_operations.revoke_owner(
        settings, operator=OPERATOR, tenant_id=TENANT, owner=owner, reason="again"
    )

    assert revoked == [str(created.key.key_id)]
    assert again == []


@pytest.mark.asyncio
async def test_ensure_key_schema_reports_or_applies_missing_migrations(tmp_path: Path) -> None:
    """Without ``migrate`` a fresh database is reported; with it, it is migrated to head.

    Only the command that offers ``--migrate`` is told to use it. Mutant killed: the
    ``--migrate`` hint given to ``list`` and ``revoke``, which have no such option.
    """
    empty = RuntimeSettings(control_db_url=f"sqlite+aiosqlite:///{tmp_path}/fresh.db")

    with pytest.raises(api_key_operations.ApiKeySchemaMissing, match="--migrate"):
        await api_key_operations.ensure_key_schema(empty, migrate=False)
    with pytest.raises(api_key_operations.ApiKeySchemaMissing) as without_option:
        await api_key_operations.ensure_key_schema(empty, migrate=False, need=KEYS_MOVED)
    assert UPGRADE_HINT in str(without_option.value)
    assert "--migrate" not in str(without_option.value)

    assert await api_key_operations.ensure_key_schema(empty, migrate=True) is True
    assert await api_key_operations.ensure_key_schema(empty, migrate=False) is False
    assert await api_key_operations.list_keys(empty, operator=OPERATOR, tenant_id=TENANT) == []


@pytest.mark.asyncio
async def test_migrate_refuses_a_key_table_without_a_migration_stamp(tmp_path: Path) -> None:
    """A key table created outside Alembic is named, because upgrading from nothing would fail."""
    path = tmp_path / "unstamped.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE acl_api_keys (key_id TEXT PRIMARY KEY)")
    unstamped = RuntimeSettings(control_db_url=f"sqlite+aiosqlite:///{path}")

    with pytest.raises(api_key_operations.ApiKeySchemaUnstamped) as failure:
        await api_key_operations.ensure_key_schema(unstamped, migrate=True)

    message = str(failure.value)
    assert "acl_api_keys" in message and "no migration stamp" in message
    assert "alembic" in message and "--migrate" in message


@pytest.fixture
def before_keys_moved(tmp_path: Path) -> tuple[RuntimeSettings, str]:
    """Settings for a database whose key table exists, but whose keys have not moved yet."""
    dsn = f"sqlite+aiosqlite:///{tmp_path}/behind.db"
    command.upgrade(_build_config(dsn), BEFORE_KEYS_MOVED)
    return RuntimeSettings(control_db_url=dsn), dsn


async def _version(dsn: str) -> str:
    """Return the revision the database is stamped at."""
    engine = create_control_plane_engine(dsn)
    try:
        async with engine.connect() as connection:
            return str(
                (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar()
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_migrate_upgrades_a_database_behind_head(
    before_keys_moved: tuple[RuntimeSettings, str],
) -> None:
    """``migrate`` upgrades a database behind head, and a second run changes nothing."""
    behind, dsn = before_keys_moved

    assert await api_key_operations.ensure_key_schema(behind, migrate=True) is True

    assert await _version(dsn) == head_revision(dsn)
    assert await api_key_operations.ensure_key_schema(behind, migrate=True) is False


@pytest.mark.asyncio
async def test_a_database_before_the_key_move_is_behind_for_every_command(
    before_keys_moved: tuple[RuntimeSettings, str],
) -> None:
    """Before 0055 the keys still sit in the old table, so even ``list`` and ``revoke`` stop.

    Each refusal says how to upgrade; only ``bootstrap-admin``'s names ``--migrate``.
    Mutants killed: ``KEYS_MOVED`` trusting any database that has ``acl_api_keys``, where
    ``revoke --owner`` would report no key while the owner's keys stay active; and the
    ``--migrate`` hint given to ``list`` and ``revoke``, which have no such option.
    """
    behind, dsn = before_keys_moved
    messages = {}

    for need in (HEAD, KEYS_MOVED):
        with pytest.raises(api_key_operations.ApiKeySchemaBehind) as raised:
            await api_key_operations.ensure_key_schema(behind, migrate=False, need=need)
        messages[need] = str(raised.value)

    for message in messages.values():
        assert BEFORE_KEYS_MOVED in message and head_revision(dsn) in message
        assert UPGRADE_HINT in message
    assert "--migrate" in messages[HEAD]
    assert "--migrate" not in messages[KEYS_MOVED]
    assert await _version(dsn) == BEFORE_KEYS_MOVED


@pytest.mark.asyncio
async def test_a_key_move_that_stopped_part_way_is_behind_for_list_and_revoke(
    before_keys_moved: tuple[RuntimeSettings, str],
) -> None:
    """SQLite keeps the new column of a 0055 that then failed, with no key moved yet.

    Mutant killed: the column read as proof of the move, so ``list`` shows no key and
    ``revoke`` calls a live key unknown, and neither says to finish the upgrade.
    """
    behind, dsn = before_keys_moved
    with sqlite3.connect(dsn.removeprefix("sqlite+aiosqlite:///")) as connection:
        connection.execute(
            "INSERT INTO mcp_api_keys (key_id, tenant_id, owner, name, secret_hash, environment, "
            "created_at, created_by, expires_at) VALUES (?, 'acme', 'user:alex', 'ci', ?, 'dev', "
            "'2026-12-01 00:00:00', 'op', '2026-12-20 00:00:00')",
            ("0" * 24, "0" * 64),
        )
    with pytest.raises(IntegrityError):
        await asyncio.to_thread(command.upgrade, _build_config(dsn), "0055")
    with sqlite3.connect(dsn.removeprefix("sqlite+aiosqlite:///")) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(acl_api_keys)")}
    assert api_key_operations.MOVED_KEYS_COLUMN in columns

    with pytest.raises(api_key_operations.ApiKeySchemaBehind, match=BEFORE_KEYS_MOVED):
        await api_key_operations.ensure_key_schema(behind, migrate=False, need=KEYS_MOVED)


@pytest.mark.asyncio
async def test_list_and_revoke_accept_a_database_a_newer_release_migrated(
    settings: RuntimeSettings,
) -> None:
    """A revision this release does not ship is newer than 0055, so revoking still works.

    Mutant killed: an unknown stamp refused, which stops an offboarding during an upgrade.
    """
    path = settings.control_db_url.get_secret_value().removeprefix("sqlite+aiosqlite:///")
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE alembic_version SET version_num = '9999'")

    accepted = await api_key_operations.ensure_key_schema(settings, migrate=False, need=KEYS_MOVED)

    assert accepted is False


@pytest.mark.asyncio
async def test_list_and_revoke_accept_a_database_behind_head_once_the_keys_moved(
    settings: RuntimeSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database at or after 0055 but behind a newer head still serves ``list`` and ``revoke``.

    Mutant killed: the key-move check inverted, which stops revocation on every database
    that is merely behind.
    """
    monkeypatch.setattr(migrations, "head_revision", lambda dsn: "9999")

    assert (
        await api_key_operations.ensure_key_schema(settings, migrate=False, need=KEYS_MOVED)
        is False
    )
    with pytest.raises(api_key_operations.ApiKeySchemaBehind):
        await api_key_operations.ensure_key_schema(settings, migrate=False)


@pytest.mark.asyncio
async def test_revoke_key_distinguishes_unknown_from_already_revoked(
    settings: RuntimeSettings,
) -> None:
    """Revoking reports a revoked key, an already revoked one and an unknown ID apart."""
    created = await _bootstrap(settings)

    async def revoke(key_id: str) -> str:
        return await api_key_operations.revoke_key(
            settings, operator=OPERATOR, key_id=key_id, reason="r"
        )

    assert await revoke(str(created.key.key_id)) == "revoked"
    assert await revoke(str(created.key.key_id)) == "already_revoked"
    assert await revoke("f" * 24) == "not_found"
