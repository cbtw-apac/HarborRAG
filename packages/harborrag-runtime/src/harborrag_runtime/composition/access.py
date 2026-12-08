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
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

import sqlalchemy as sa

from harborrag_adapters.repositories.database.control_plane.access_reader_grants import (
    acl_tables_writable,
)
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
    create_access_engine,
)
from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_core.observability.log_events import log_event
from harborrag_engine.security.access_service import AccessService, AccessServiceOptions

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from harborrag_core.ports.access import PermissionReader
    from harborrag_runtime.config.settings import RuntimeSettings

logger = logging.getLogger("harborrag.runtime.composition")

_logged_control_login_fallback = False


@dataclass
class AccessResources:
    """The access service, its reader and the engine they share.

    Attributes:
        service: Resolves API keys to caller access.
        reader: Permission store the service reads through ``engine``.
        engine: Pooled engine on the access login; opens no connection until used.
        check_login_is_read_only: Whether ``start`` verifies the login cannot write to
            or block writes to an access table, nor create in the database or a schema.
    """

    service: AccessService
    reader: PermissionReader
    engine: AsyncEngine
    check_login_is_read_only: bool

    async def start(self) -> None:
        """Refuse to start when the access login can write to, block or shadow an ACL table.

        Does nothing when ``check_login_is_read_only`` is false.

        Raises:
            HarborConfigurationError: The login can write to or block the tables named,
                or create in the database or schemas named.
            HarborUnavailableError: The database cannot be reached or read.
        """
        if not self.check_login_is_read_only:
            return
        writable = await acl_tables_writable(self.engine)
        if writable:
            raise HarborConfigurationError(
                "HARBORRAG_ACCESS_DB_URL names a login that can write to or block writes "
                f"to access tables, or create objects that shadow them: {', '.join(writable)}"
            )

    async def aclose(self) -> None:
        """Close every pooled connection."""
        await self.engine.dispose()


def open_access_resources(settings: RuntimeSettings) -> AccessResources:
    """Build the access service on the access login without connecting.

    In dev with no ``access_db_url`` the control database login is used and the
    read-only check is off. The check runs only for an explicit PostgreSQL URL outside
    dev.

    Args:
        settings: Runtime settings; ``access_*`` fields and ``env`` decide the wiring.

    Returns:
        Resources the caller starts with ``start`` and closes with ``aclose``.

    Raises:
        HarborConfigurationError: ``access_db_url`` is unset outside dev.
    """
    if settings.access_db_url is not None:
        dsn = settings.access_db_url.get_secret_value()
        check = settings.env != "dev" and sa.make_url(dsn).get_backend_name() == "postgresql"
    elif settings.env == "dev":
        dsn = settings.control_db_url.get_secret_value()
        check = False
        _log_control_login_fallback()
    else:
        raise HarborConfigurationError(
            "HARBORRAG_ACCESS_DB_URL is required when HARBORRAG_ENV is staging or prod"
        )
    lookup_timeout = timedelta(seconds=settings.access_lookup_timeout_seconds)
    engine = create_access_engine(dsn, lookup_timeout=lookup_timeout)
    reader = SqlPermissionReader(engine, timeout=lookup_timeout)
    service = AccessService(
        reader,
        AccessServiceOptions(
            environment=settings.env,
            cache_ttl=timedelta(seconds=settings.access_cache_ttl_seconds),
        ),
    )
    return AccessResources(
        service=service, reader=reader, engine=engine, check_login_is_read_only=check
    )


def _log_control_login_fallback() -> None:
    """Log once per process that permission lookups run on the control login."""
    global _logged_control_login_fallback  # noqa: PLW0603 - once-per-process log
    if _logged_control_login_fallback:
        return
    _logged_control_login_fallback = True
    log_event(logger, "access.lookups_use_control_login")
