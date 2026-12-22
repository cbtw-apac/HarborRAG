"""Reader-only service composition and ownership.

Everything built here only reads. Over Postgres the application refuses to connect
retrieval when its control database login can read a table outside the MCP allow-list,
write to any table, or create objects. In dev only the MCP login is refused, and any other
login gets a warning. The key check, the tool registry and the retrieval service share this
application's one access service and its one connection pool, which reads permissions
on the access database login. In dev without ``HARBORRAG_ACCESS_DB_URL`` it reads on
the control database login instead, which in the MCP server is the MCP login. Open no
second access service here.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_core.observability.log_events import log_event
from harborrag_engine.tools.catalog import build_reader_tool_catalog
from harborrag_engine.tools.dispatcher import ToolInvoker
from harborrag_engine.tools.references import KnowledgeReferenceStore
from harborrag_runtime.observability.tool_audit import build_tool_execution_audit
from harborrag_runtime.retrieval.facades import GraphFacade, KnowledgeFacade, RetrievalFacade

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from harborrag_core.ports.tenant_directory import TenantDirectory
    from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
    from harborrag_engine.security import AccessService
    from harborrag_runtime.composition.access import AccessResources
    from harborrag_runtime.config.settings import RuntimeSettings
    from harborrag_runtime.config_store import CachedConfigProvider

logger = logging.getLogger("harborrag.runtime.composition")

_SQLITE_DSN_PREFIX = "sqlite"
_CONFIG_POOL_SIZE = 2
_CONFIG_MAX_OVERFLOW = 2


@dataclass
class ReaderApplication:
    """The reader-only services of one process and the resources behind them.

    Attributes:
        settings: The runtime settings the services are built from.
        references: Knowledge references shared with the tool catalog.
        config_provider: Tenant-level settings over Postgres, or None on SQLite.
        tenant_directory: Finds the tenants that hold content, or None on SQLite.
            It crosses tenants, so reader tools never receive it.
        access: Resolves each caller's key and checks each request for the key check,
            the tool registry and the retrieval service's final check, which share its
            cache and pool. It reads through ``HARBORRAG_ACCESS_DB_URL``, or in dev without
            it ``HARBORRAG_CONTROL_DB_URL``.
    """

    settings: RuntimeSettings
    references: KnowledgeReferenceStore = field(default_factory=KnowledgeReferenceStore)
    _service: RuntimeRetrievalService | None = field(default=None, init=False, repr=False)
    config_provider: CachedConfigProvider | None = field(default=None, init=False, repr=False)
    tenant_directory: TenantDirectory | None = field(default=None, init=False, repr=False)
    access: AccessService = field(init=False, repr=False)
    _access_resources: AccessResources = field(init=False, repr=False)
    _config_engine: AsyncEngine | None = field(default=None, init=False, repr=False)
    _logins_checked: bool = field(default=False, init=False, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        """Build the facades, the tool catalog, the access service and the Postgres readers.

        Raises:
            HarborConfigurationError: The access database URL is missing outside dev, or
                the access or the control database URL is not usable. The message names
                the setting, never its URL.
        """
        from harborrag_runtime.composition import access as access_composition

        self.retrieval = RetrievalFacade(self)
        self.graph = GraphFacade(self)
        self.knowledge = KnowledgeFacade(self)
        self.tools = build_reader_tool_catalog(self, self.references)
        self.invoker = ToolInvoker(self.tools, audit=build_tool_execution_audit())
        self._access_resources = access_composition.open_access_resources(self.settings)
        self.access = self._access_resources.service
        self._build_control_database_readers()

    async def _retrieval_service(self) -> RuntimeRetrievalService:
        """Connect the retrieval backends on first use and reuse them afterwards.

        Both database logins are checked before the first connect, so a caller that never
        ran ``start`` gets no retrieval with a login ``start`` would refuse. Retrieval checks
        with this application's access service and never closes it.
        """
        async with self._lock:
            if self._service is None:
                from harborrag_runtime.retrieval.composition import connect_retrieval_service

                await self._check_logins()
                self._service = await connect_retrieval_service(self.settings, access=self.access)
            return self._service

    async def _check_logins(self) -> None:
        """Refuse an over-privileged control or access login, once per application.

        The checks run again only when one of them failed or could not be completed.
        """
        if self._logins_checked:
            return
        if self._config_engine is not None:
            await _require_reader_grants(self._config_engine, env=self.settings.env)
        await self._access_resources.start()
        self._logins_checked = True

    async def start(self) -> None:
        """Start the settings provider, check both logins' grants, then connect retrieval.

        Over Postgres, a control database login that can read a table outside the MCP
        allow-list, write to any table, or create objects, stops the start before any
        retrieval backend connects. In dev that holds for the MCP login only, and any other
        login is served with a warning. An access login that can write to or block an access
        table stops the start too, outside dev.

        Raises:
            HarborUnavailableError: The settings store is unreachable, or a login's
                grants cannot be read.
            HarborConfigurationError: The control database login can read a table outside
                the allow-list, write to a table or create objects, or the access login
                can write to or block an access table. The message names what it reaches.
        """
        if self.config_provider is not None:
            await self.config_provider.start()
        await self._retrieval_service()

    def _build_control_database_readers(self) -> None:
        """Build the settings provider and the tenant directory over Postgres.

        Both exist before :meth:`start` and share one small connection pool. The
        settings provider is not started here. Only a SQLite URL is passed over, so a URL
        of an unknown database is refused instead of served without the login check.

        Raises:
            HarborConfigurationError: ``HARBORRAG_CONTROL_DB_URL`` is not a valid database
                URL, or names no installed async driver.
        """
        dsn = self.settings.control_db_url.get_secret_value()
        if dsn.startswith(_SQLITE_DSN_PREFIX):
            return
        from harborrag_adapters.repositories.database.control_plane.engine import (
            create_control_plane_engine,
        )
        from harborrag_adapters.repositories.database.ingestion_control.tenant_directory import (
            SqlTenantDirectory,
        )
        from harborrag_runtime.composition.access import CONTROL_DB_VARIABLE, url_errors_name
        from harborrag_runtime.composition.config_store import build_config_provider

        with url_errors_name(CONTROL_DB_VARIABLE):
            self._config_engine = create_control_plane_engine(
                dsn,
                pool_size=_CONFIG_POOL_SIZE,
                max_overflow=_CONFIG_MAX_OVERFLOW,
                pool_pre_ping=True,
            )
        self.config_provider = build_config_provider(self.settings, engine=self._config_engine)
        self.tenant_directory = SqlTenantDirectory(self._config_engine)

    async def aclose(self) -> None:
        """Stop the settings provider and release every connection this application opened.

        The settings provider closes first, then its connection pool, then retrieval, then
        the access pool retrieval checks with. Each one closes even when an earlier close
        fails, and the failure still propagates. When several fail, the last failure
        propagates with the earlier one as its context.
        """
        try:
            await self._close_settings_readers()
        finally:
            try:
                await self._close_retrieval()
            finally:
                await self._access_resources.aclose()

    async def _close_settings_readers(self) -> None:
        """Stop the settings provider, then dispose of its pool even when the stop fails."""
        try:
            if self.config_provider is not None:
                await self.config_provider.aclose()
        finally:
            if self._config_engine is not None:
                await self._config_engine.dispose()

    async def _close_retrieval(self) -> None:
        """Close the retrieval service once, if it was connected."""
        async with self._lock:
            if self._service is not None:
                service, self._service = self._service, None
                await service.aclose()


async def _require_reader_grants(engine: AsyncEngine, *, env: str) -> None:
    """Refuse to serve while the login can read off the allow-list, write or create.

    The session's own login is judged, whatever its name. In dev a login other than the MCP
    one gets a warning instead, because a developer's own control database often has only
    its owner. The error tells such a login to use the MCP one: the migrations that fix the
    MCP login's grants change no other login's.

    The fix comes before the names, because a start-up report may cut a long list
    short. An entry can come from a role membership or an ownership as well as from a
    grant to the login itself, so the message names all three.
    """
    from harborrag_adapters.repositories.database.control_plane.reader_grants import (
        MCP_READER_LOGIN,
        tables_beyond_reader_grants,
    )

    reach = await tables_beyond_reader_grants(engine)
    if not reach.beyond:
        return
    remedy = "apply the control-plane migrations, which set its grants"
    if reach.login != MCP_READER_LOGIN:
        if env == "dev":
            log_event(
                logger,
                "reader.control_login_over_privileged",
                level=logging.WARNING,
                hint="point HARBORRAG_CONTROL_DB_URL at the harborrag_mcp login; "
                "outside dev this login is refused",
                reached_count=len(reach.beyond),
            )
            return
        remedy = f"point HARBORRAG_CONTROL_DB_URL at the {MCP_READER_LOGIN} login"
    raise HarborConfigurationError(
        f"Postgres login {reach.login} reaches {len(reach.beyond)} tables, databases or "
        f"schemas beyond its read-only MCP allow-list; {remedy}, or remove the grant, "
        f"membership or ownership behind each of: {', '.join(reach.beyond)}"
    )


def open_reader_application(settings: RuntimeSettings) -> ReaderApplication:
    """Build the reader application for ``settings`` without connecting it."""
    return ReaderApplication(settings)
