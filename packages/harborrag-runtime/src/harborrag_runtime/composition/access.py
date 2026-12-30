"""Compose the access service and the database login it reads permissions with.

Outside dev the access store is a separate read-only login, ``HARBORRAG_ACCESS_DB_URL``,
and the builder refuses to run without it. The refusal lives here, not in
``RuntimeSettings``, so the worker, MCP and CLI processes that never open the access
store keep starting. Nothing connects until ``AccessResources.start``. Logs and errors
name settings and tables, never a URL or credential.

Typical usage example:

    resources = open_access_resources(settings)
    await resources.start()
    context = await resources.service.context_for_key(raw_key)
    await resources.aclose()

    admin = open_access_admin(settings, forget_key=resources.service.forget_key)
    await admin.service.bootstrap_admin(request, deliver=deliver)
    await admin.aclose()
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

import sqlalchemy as sa

from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
    SqlAccessAdminStore,
)
from harborrag_adapters.repositories.database.control_plane.access_reader_grants import (
    acl_tables_writable,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
    is_memory_sqlite_url,
)
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
    create_access_engine,
)
from harborrag_core.contracts.errors import HarborConfigurationError, HarborUnavailableError
from harborrag_core.observability.log_events import log_event
from harborrag_engine.security.access_admin_service import (
    AccessAdminOptions,
    AccessAdminService,
)
from harborrag_engine.security.access_service import AccessService, AccessServiceOptions
from harborrag_runtime.config.settings import CONTROL_DB_POOL_RECYCLE_SECONDS
from harborrag_runtime.observability.access_telemetry import shared_access_telemetry

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from harborrag_core.schemas.ids import ApiKeyId
    from harborrag_runtime.config.settings import RuntimeSettings

logger = logging.getLogger("harborrag.runtime.composition")

ACCESS_DB_VARIABLE = "HARBORRAG_ACCESS_DB_URL"
CONTROL_DB_VARIABLE = "HARBORRAG_CONTROL_DB_URL"
LOGIN_CHECK_TIMEOUT = timedelta(seconds=10)
"""Longest ``AccessResources.start`` waits for the access login's grants to be read."""

_logged_control_login_fallback = False
_running_login_checks: set[asyncio.Task[tuple[str, ...]]] = set()


@dataclass
class AccessResources:
    """The access service, its reader and the engine they share.

    Attributes:
        service: Resolves API keys to caller access.
        reader: Permission store the service reads through ``engine``; closed first.
        engine: Pooled engine on the access login; opens no connection until used.
        check_login_is_read_only: Whether ``start`` verifies the login cannot write to
            or block writes to an access table, nor create in the database or a schema.
    """

    service: AccessService
    reader: SqlPermissionReader
    engine: AsyncEngine
    check_login_is_read_only: bool

    async def start(self) -> None:
        """Refuse to start when the access login can write to, block or shadow an ACL table.

        Does nothing when ``check_login_is_read_only`` is false.

        Raises:
            HarborConfigurationError: The login can write to or block the tables named,
                or create in the database or schemas named.
            HarborUnavailableError: The database cannot be reached or read, or does not
                answer within ``LOGIN_CHECK_TIMEOUT``.
        """
        if not self.check_login_is_read_only:
            return
        writable = await _login_grants(self.engine)
        if writable:
            raise HarborConfigurationError(
                "HARBORRAG_ACCESS_DB_URL names a login that can write to or block writes "
                f"to access tables, or create objects that shadow them: {', '.join(writable)}"
            )

    async def aclose(self) -> None:
        """Release the reader's abandoned lookups, then close every pooled connection."""
        await self.reader.aclose()
        await self.engine.dispose()


def open_access_resources(settings: RuntimeSettings) -> AccessResources:
    """Build the access service on the access login without connecting.

    In dev with no ``access_db_url`` the control database login is used and the
    read-only check is off. The check runs only for an explicit PostgreSQL URL outside
    dev. Errors name the setting at fault, never its URL. The service reports to the
    process's shared access telemetry.

    Args:
        settings: Runtime settings; ``access_*`` fields and ``env`` decide the wiring.

    Returns:
        Resources the caller starts with ``start`` and closes with ``aclose``.

    Raises:
        HarborConfigurationError: ``access_db_url`` is unset outside dev, is not a valid
            database URL, names no installed async driver, or names SQLite outside dev or
            an in-memory SQLite database.
    """
    dsn, variable = _access_dsn(settings)
    with url_errors_name(variable):
        url = sa.make_url(dsn)
    _refuse_unusable_store(url, variable, settings.env)
    if settings.access_db_url is None:
        _log_control_login_fallback()
    check = settings.env != "dev" and url.get_backend_name() == "postgresql"
    lookup_timeout = timedelta(seconds=settings.access_lookup_timeout_seconds)
    with url_errors_name(variable):
        engine = create_access_engine(dsn, lookup_timeout=lookup_timeout)
    reader = SqlPermissionReader(engine, timeout=lookup_timeout)
    service = AccessService(
        reader,
        AccessServiceOptions(
            environment=settings.env,
            cache_ttl=timedelta(seconds=settings.access_cache_ttl_seconds),
        ),
        telemetry=shared_access_telemetry(),
    )
    return AccessResources(
        service=service, reader=reader, engine=engine, check_login_is_read_only=check
    )


@dataclass
class AccessAdminResources:
    """The access admin service, its reader and the owner-login engine they share.

    Attributes:
        service: Applies access changes, including a tenant's first admin.
        reader: Permission store the service re-reads grants from; closed first.
        engine: Pooled engine on the control database owner login; opens no connection
            until used.
    """

    service: AccessAdminService
    reader: SqlPermissionReader
    engine: AsyncEngine

    async def aclose(self) -> None:
        """Release the reader's abandoned lookups, then close every pooled connection."""
        await self.reader.aclose()
        await self.engine.dispose()


def open_access_admin(
    settings: RuntimeSettings, *, forget_key: Callable[[ApiKeyId], None]
) -> AccessAdminResources:
    """Build the access admin service on the control database owner login without connecting.

    Never uses the read-only access login: every admin change writes. The reader also
    runs on this login, so each call checks the actor's key and fresh grants with the same
    login that writes the change (PR6-R3). The search path keeps ``HARBORRAG_ACCESS_DB_URL``.
    The API keeps this engine open, so a connection is pinged before use: one that the
    database dropped is replaced instead of failing the change.

    Args:
        settings: Runtime settings; ``control_db_url`` and ``env`` decide the wiring.
        forget_key: Drops a revoked key's cached contexts in this process.

    Returns:
        Resources the caller closes with ``aclose``.
    """
    engine = create_control_plane_engine(
        settings.control_db_url.get_secret_value(),
        pool_pre_ping=True,
        pool_recycle=CONTROL_DB_POOL_RECYCLE_SECONDS,
    )
    lookup_timeout = timedelta(seconds=settings.access_lookup_timeout_seconds)
    reader = SqlPermissionReader(engine, timeout=lookup_timeout)
    store = SqlAccessAdminStore(create_session_factory(engine))
    service = AccessAdminService(
        reader,
        store,
        AccessAdminOptions(environment=settings.env),
        forget_key=forget_key,
    )
    return AccessAdminResources(service=service, reader=reader, engine=engine)


async def _login_grants(engine: AsyncEngine) -> tuple[str, ...]:
    """Read what the access login may write to or create, within ``LOGIN_CHECK_TIMEOUT``.

    The read runs in its own task, awaited through ``asyncio.shield``. At the deadline
    the task is cancelled and not awaited, because cancelling a query on a silent peer
    can block without bound inside asyncpg. PostgreSQL's ``statement_timeout`` cannot
    bound that case: a silent peer never reports it.

    Raises:
        HarborUnavailableError: The database cannot be reached or read, or does not
            answer within the deadline.
    """
    check = asyncio.create_task(acl_tables_writable(engine))
    _running_login_checks.add(check)
    check.add_done_callback(_forget_login_check)
    try:
        async with asyncio.timeout(LOGIN_CHECK_TIMEOUT.total_seconds()):
            return await asyncio.shield(check)
    except TimeoutError as exc:
        raise HarborUnavailableError("the access login's grants cannot be read") from exc
    finally:
        check.cancel()


def _forget_login_check(check: asyncio.Task[tuple[str, ...]]) -> None:
    """Drop a finished login check, consuming its outcome."""
    _running_login_checks.discard(check)
    if not check.cancelled():
        check.exception()


def validate_canary_database(settings: RuntimeSettings, *, stack_dsn: str) -> None:
    """Require management, ingestion and access logins to name the same database.

    Args:
        settings: The operator settings with the management file's DSN.
        stack_dsn: The stack control database URL before the management override.

    Raises:
        HarborConfigurationError: A target is missing, invalid or differs. Only login
            credentials may differ. Query options can redirect a connection.
    """
    management = _database_target(
        settings.control_db_url.get_secret_value(), "HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE"
    )
    targets = [(stack_dsn, CONTROL_DB_VARIABLE)]
    if settings.access_db_url is not None:
        targets.append(_access_dsn(settings))
    for dsn, variable in targets:
        if _database_target(dsn, variable) != management:
            raise HarborConfigurationError(
                f"{variable} must name the same database as HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE"
            )


def _database_target(dsn: str, variable: str) -> sa.URL:
    """Compare explicit database names independently of their login credentials."""
    with url_errors_name(variable):
        url = sa.make_url(dsn)
    if not url.database or is_memory_sqlite_url(url):
        raise HarborConfigurationError(f"{variable} must name a persistent database")
    return url._replace(username=None, password=None)


def _access_dsn(settings: RuntimeSettings) -> tuple[str, str]:
    """Return the access store's URL and the environment variable that supplies it."""
    if settings.access_db_url is not None:
        return settings.access_db_url.get_secret_value(), ACCESS_DB_VARIABLE
    if settings.env == "dev":
        return settings.control_db_url.get_secret_value(), CONTROL_DB_VARIABLE
    raise HarborConfigurationError(
        f"{ACCESS_DB_VARIABLE} is required when HARBORRAG_ENV is staging or prod"
    )


@contextmanager
def url_errors_name(variable: str) -> Iterator[None]:
    """Turn the errors of an unusable database URL into one that names ``variable``.

    The original error is dropped from the chain, because its text can quote the URL
    and the URL can hold the login's password.

    Args:
        variable: The environment variable that supplies the URL.

    Raises:
        HarborConfigurationError: The URL cannot be parsed, or its driver is unknown, not
            installed or not async.
    """
    try:
        yield
    except (sa.exc.NoSuchModuleError, sa.exc.InvalidRequestError, ImportError):
        raise HarborConfigurationError(
            f"{variable} names no installed async database driver; "
            "start the URL with postgresql+asyncpg://"
        ) from None
    except (sa.exc.ArgumentError, ValueError):
        raise HarborConfigurationError(f"{variable} is not a valid database URL") from None


def _refuse_unusable_store(url: sa.URL, variable: str, env: str) -> None:
    """Refuse SQLite outside dev, and an in-memory SQLite database anywhere.

    Outside dev a SQLite access store is not the control database, so its grants are
    stale or missing. An in-memory database is private to its engine, so it never holds
    the control plane's access tables.
    """
    if url.get_backend_name() != "sqlite":
        return
    if env != "dev":
        raise HarborConfigurationError(
            f"{variable} names a SQLite database, which is development-only; "
            "use PostgreSQL when HARBORRAG_ENV is staging or prod"
        )
    if is_memory_sqlite_url(url):
        raise HarborConfigurationError(
            f"{variable} names an in-memory SQLite database, which the access store "
            "cannot share with the control plane; use a file or a server database"
        )


def _log_control_login_fallback() -> None:
    """Log once per process that permission lookups run on the control login."""
    global _logged_control_login_fallback  # noqa: PLW0603 - once-per-process log
    if _logged_control_login_fallback:
        return
    _logged_control_login_fallback = True
    log_event(logger, "access.lookups_use_control_login")
