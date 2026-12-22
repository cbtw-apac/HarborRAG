"""Operator entry points for API keys, one coroutine per ``auth keys`` command.

Each call opens the control-plane database with the operator's own credentials, runs
one management operation and closes the engine again. Nothing here issues a key or
handles a raw key: ``harborrag auth bootstrap-admin`` issues the first one.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, assert_never

from harborrag_engine.security import ApiKeyManagementService, KeyNotFound

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from sqlalchemy.ext.asyncio import AsyncEngine

    from harborrag_core.ports.api_keys import ApiKeyRecord
    from harborrag_runtime.config.settings import RuntimeSettings

KEY_TABLE = "acl_api_keys"
"""The table every API key lives in."""
KEYS_MOVED_REVISION = "0055"
"""The migration that moved every key into ``KEY_TABLE``."""
MOVED_KEYS_COLUMN = "legacy_owner"
"""The column of ``KEY_TABLE`` that migration added; SQLite keeps it when the move failed."""
UPGRADE_HINT = "start the API once (it applies the control-plane migrations)"
"""How an operator brings the control database up to this release."""
MIGRATE_HINT = f"{UPGRADE_HINT} or re-run with --migrate"
"""The same, for a command that offers ``--migrate``."""


class KeySchemaNeed(Enum):
    """What a command needs from the control database before it runs.

    Attributes:
        HEAD: Every packaged migration. ``bootstrap-admin`` needs it, because it writes
            the newest constraints, and it offers ``--migrate``.
        KEYS_MOVED: Migration 0055 or a later one, which moved every key into
            ``KEY_TABLE``. ``list`` and ``revoke`` need only that, and have no
            ``--migrate``.
    """

    HEAD = "head"
    KEYS_MOVED = "keys_moved"

    @property
    def remedy(self) -> str:
        """How the operator of a command with this need upgrades the database."""
        match self:
            case KeySchemaNeed.HEAD:
                return MIGRATE_HINT
            case KeySchemaNeed.KEYS_MOVED:
                return UPGRADE_HINT
            case _:
                assert_never(self)


class ApiKeySchemaMissing(RuntimeError):
    """The control database has not been migrated to the key table yet.

    Args:
        target: The database, without credentials, for the message.
        remedy: How the operator upgrades the database, from ``KeySchemaNeed.remedy``.
    """

    def __init__(self, target: str | None = None, *, remedy: str = MIGRATE_HINT) -> None:
        where = f" in {target}" if target else ""
        super().__init__(f"the {KEY_TABLE} table does not exist{where}: {remedy}")


class ApiKeySchemaBehind(RuntimeError):
    """The control database exists but is stamped older than the packaged head.

    Args:
        target: The database, without credentials, for the message.
        current: The revision the database is stamped at, if any.
        head: The newest revision this release ships.
        remedy: How the operator upgrades the database, from ``KeySchemaNeed.remedy``.
    """

    def __init__(
        self, target: str | None, current: str | None, head: str, *, remedy: str = MIGRATE_HINT
    ) -> None:
        where = f" in {target}" if target else ""
        super().__init__(
            f"the control database{where} is at migration {current or 'none'} but this "
            f"release expects {head}: {remedy}"
        )


class ApiKeySchemaUnstamped(RuntimeError):
    """The key table exists but Alembic never stamped the database, so it cannot migrate.

    Args:
        target: The database, without credentials, for the message.
    """

    def __init__(self, target: str | None = None) -> None:
        where = f" in {target}" if target else ""
        super().__init__(
            f"the {KEY_TABLE} table exists{where} but the database has no migration stamp: "
            "stamp it with alembic at the revision its schema matches, then re-run with "
            "--migrate"
        )


class ApiKeySchemaStopped(RuntimeError):
    """A pending migration refused to run until the operator changes something first.

    Args:
        reason: What stopped it and what to do, as the migration itself says.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)


class ApiKeyRejected(RuntimeError):
    """The database refused a key row; the SQL error is dropped, it carries bound values."""

    def __init__(self) -> None:
        super().__init__(
            "the database rejected the key row, which usually means its schema is older than "
            "this release: re-run with --migrate or start the API once to apply migrations"
        )


def describe_target(dsn: str) -> str:
    """Return ``scheme://host:port/database`` with credentials dropped, for messages."""
    from urllib.parse import urlsplit

    parts = urlsplit(dsn)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}{parts.path}"


def key_state(record: ApiKeyRecord, *, now: datetime | None = None) -> str:
    """Return ``active``, ``expired`` or ``revoked``; never stored, always derived."""
    if record.revoked_at is not None:
        return "revoked"
    if record.expires_at <= (now or datetime.now(UTC)):
        return "expired"
    return "active"


def describe(record: ApiKeyRecord) -> dict[str, Any]:
    """Return the safe, operator-facing view of one key: no hash, no secret."""
    return {
        "key_id": record.key_id,
        "tenant_id": record.tenant_id,
        "owner": record.owner,
        "name": record.name,
        "environment": record.environment,
        "state": key_state(record),
        "created_at": record.created_at.isoformat(),
        "created_by": record.created_by,
        "expires_at": record.expires_at.isoformat(),
        "revoked_at": record.revoked_at.isoformat() if record.revoked_at else None,
        "revoked_by": record.revoked_by,
        "revocation_reason": record.revocation_reason,
    }


async def _service(settings: RuntimeSettings) -> tuple[ApiKeyManagementService, AsyncEngine]:
    """Return the key management service over the control database, and its engine."""
    from harborrag_adapters.repositories.database.control_plane.engine import (
        create_control_plane_engine,
        create_session_factory,
    )
    from harborrag_adapters.repositories.database.control_plane.mcp_api_keys import (
        SqlApiKeyManager,
    )

    engine = create_control_plane_engine(settings.control_db_url.get_secret_value())
    manager = SqlApiKeyManager(create_session_factory(engine))
    return ApiKeyManagementService(manager, environment=settings.env), engine


def _key_table_columns(sync_connection: Connection) -> frozenset[str] | None:
    """Return the column names of ``KEY_TABLE``, or ``None`` when the table is missing."""
    from sqlalchemy import inspect

    inspector = inspect(sync_connection)
    if not inspector.has_table(KEY_TABLE):
        return None
    return frozenset(column["name"] for column in inspector.get_columns(KEY_TABLE))


def _keys_moved(dsn: str, current: str | None, columns: frozenset[str]) -> bool:
    """Whether the migration that moved the keys finished on a database stamped ``current``.

    A revision this release does not ship is newer, or older than every release it can
    upgrade; only the newer one has the column.
    """
    from harborrag_adapters.repositories.database.control_plane.migrations import (
        includes_revision,
    )

    if current is None:
        return False
    moved = includes_revision(dsn, current, KEYS_MOVED_REVISION)
    return MOVED_KEYS_COLUMN in columns if moved is None else moved


async def ensure_key_schema(
    settings: RuntimeSettings, *, migrate: bool, need: KeySchemaNeed = KeySchemaNeed.HEAD
) -> bool:
    """Check the control database; with ``migrate`` apply pending migrations instead.

    With ``migrate``, a key table in a database Alembic never stamped is refused: there
    is no revision to upgrade from. Without ``migrate`` nothing is ever changed.

    ``list`` and ``revoke`` need ``KeySchemaNeed.KEYS_MOVED``: they read and update
    only columns that every release since migration 0055 has, so a database that is
    merely behind keeps working for them. Until 0055 has finished, the keys are still in
    the old table, so such a database is behind for every command. Migrations are the API's job
    in normal operation; ``--migrate`` is the operator's shortcut, run with the same
    owner credentials the API would use. A refusal tells the operator how to upgrade,
    naming ``--migrate`` only for the command that has it.

    Args:
        settings: Runtime settings naming the control database.
        migrate: Apply pending migrations instead of reporting them.
        need: What the calling command needs from the database.

    Returns:
        ``True`` when migrations were applied because the database was behind head.

    Raises:
        ApiKeySchemaUnstamped: With ``migrate``, the key table exists without a stamp.
        ApiKeySchemaStopped: With ``migrate``, a pending migration stopped on purpose.
        ApiKeySchemaMissing: Without ``migrate``, the key table does not exist.
        ApiKeySchemaBehind: Without ``migrate``, the database does not meet ``need``.
    """
    from harborrag_adapters.repositories.database.control_plane.engine import (
        create_control_plane_engine,
    )
    from harborrag_adapters.repositories.database.control_plane.migrations import (
        current_revision,
        head_revision,
        run_migrations,
    )
    from harborrag_adapters.repositories.errors import MigrationStoppedError

    dsn = settings.control_db_url.get_secret_value()
    head = head_revision(dsn)
    engine = create_control_plane_engine(dsn)
    try:
        async with engine.connect() as connection:
            columns = await connection.run_sync(_key_table_columns)
            current = await connection.run_sync(current_revision)
    finally:
        await engine.dispose()
    behind = current != head
    if migrate:
        if columns is not None and current is None:
            raise ApiKeySchemaUnstamped(describe_target(dsn))
        if behind:
            try:
                run_migrations(dsn)
            except MigrationStoppedError as error:
                raise ApiKeySchemaStopped(str(error)) from error
        return behind
    if columns is None:
        raise ApiKeySchemaMissing(describe_target(dsn), remedy=need.remedy)
    met = not behind or (need is KeySchemaNeed.KEYS_MOVED and _keys_moved(dsn, current, columns))
    if not met:
        raise ApiKeySchemaBehind(describe_target(dsn), current, head, remedy=need.remedy)
    return False


async def list_keys(
    settings: RuntimeSettings, *, operator: str, tenant_id: str
) -> list[dict[str, Any]]:
    """Return the safe view of every key of one tenant, newest first.

    Args:
        settings: Runtime settings naming the control database.
        operator: Who lists the keys.
        tenant_id: Tenant of the keys.

    Returns:
        One ``describe`` view per key, revoked and expired ones included.
    """
    service, engine = await _service(settings)
    try:
        records = await service.list_keys(operator=operator, tenant_id=tenant_id)
        return [describe(record) for record in records]
    finally:
        await engine.dispose()


async def revoke_key(
    settings: RuntimeSettings, *, operator: str, key_id: str, reason: str
) -> Literal["revoked", "already_revoked", "not_found"]:
    """Revoke one key by ID, in whichever tenant it is.

    Args:
        settings: Runtime settings naming the control database.
        operator: Who revokes the key, recorded with it and in the audit log.
        key_id: Key to revoke.
        reason: Why, recorded with the key.

    Returns:
        ``revoked`` when revoked now, ``already_revoked``, or ``not_found`` for an
        unknown key ID.
    """
    service, engine = await _service(settings)
    try:
        revoked = await service.revoke_key(operator=operator, key_id=key_id, reason=reason)
    except KeyNotFound:
        return "not_found"
    finally:
        await engine.dispose()
    return "revoked" if revoked else "already_revoked"


async def revoke_owner(
    settings: RuntimeSettings, *, operator: str, tenant_id: str, owner: str, reason: str
) -> list[str]:
    """Revoke every active key of one owner in one tenant.

    Args:
        settings: Runtime settings naming the control database.
        operator: Who revokes the keys, recorded with them and in the audit log.
        tenant_id: Tenant of the keys.
        owner: ``user:<user_id>``, ``group:<group_id>``, or a migrated key's old owner.
        reason: Why, recorded with each key.

    Returns:
        The IDs of the keys revoked now, oldest first.
    """
    service, engine = await _service(settings)
    try:
        return await service.revoke_owner(
            operator=operator, tenant_id=tenant_id, owner=owner, reason=reason
        )
    finally:
        await engine.dispose()
