"""Lazily created, singly closed runtime resources for the application service.

Resource lifecycle is a separate reason to change from the use cases that consume the
resources, so it lives here rather than as private helpers on AppService.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from typing import TYPE_CHECKING

from harborrag_core.invariants import HarborInvariantError
from harborrag_runtime.composition.connection_removal import ConnectionRemoval
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.ingestion_contracts import IngestionGateway
from harborrag_runtime.scheduling import ScheduleBackend
from harborrag_runtime.sdk import HarborRAG

from .tenant_models import tenant_model_sources

if TYPE_CHECKING:
    from harborrag_core.ports.events import EventBusPort
    from harborrag_core.schemas.ids import DocumentId
    from harborrag_core.security.context import AccessScope
    from harborrag_engine.security import AccessService

    from ..control_plane.schedule_models import ScheduleTimers
    from ..ingestion.ports import PublicTaskStore
    from .factories import AppServiceFactories, TaskRegistry


class AppResources:
    """Create each runtime resource at most once and release them together.

    Whether a tenant may bring its own chat models is a property of this process, not of a
    request, so it is resolved once here rather than per SDK build; ``None`` keeps the single
    process-wide chat client.

    Args:
        settings: Runtime settings every factory receives.
        factories: Factories that create the gateway, backends, SDK, registry and event bus.
        composition: Composition root the per-tenant chat model ports are read from.
    """

    def __init__(
        self,
        settings: RuntimeSettings,
        *,
        factories: AppServiceFactories,
        composition: object | None = None,
    ) -> None:
        self._settings = settings
        self._factories = factories
        self._tenant_models = tenant_model_sources(composition, settings)
        self._client: IngestionGateway | None = None
        self._schedule_backend: ScheduleBackend | None = None
        self._schedule_timers: ScheduleTimers | None = None
        self._access: AccessService | None = None
        self._retrieval_runtime: HarborRAG | None = None
        self._task_registry: TaskRegistry | None = None
        self._event_bus: EventBusPort | None = None
        self._connection_removal: ConnectionRemoval | None = None
        self._client_lock = asyncio.Lock()
        self._schedule_backend_lock = asyncio.Lock()
        self._schedule_timers_lock = asyncio.Lock()
        self._task_registry_lock = asyncio.Lock()

    async def runtime_client(self) -> IngestionGateway:
        """Return the ingestion gateway, connecting on first use."""
        if self._client is not None:
            return self._client
        async with self._client_lock:
            if self._client is None:
                self._client = await self._factories.client(self._settings)
        return self._client

    async def schedule_backend(self) -> ScheduleBackend:
        """Return the schedule backend, connecting on first use."""
        if self._schedule_backend is not None:
            return self._schedule_backend
        async with self._schedule_backend_lock:
            if self._schedule_backend is None:
                self._schedule_backend = await self._factories.schedule_backend(self._settings)
        return self._schedule_backend

    async def schedule_timers(self) -> ScheduleTimers:
        """Return the timers of ``/v1/admin/schedules``, connecting on first use.

        Raises:
            HarborUnavailableError: The timer engine cannot be reached; the next call
                tries again.
        """
        if self._schedule_timers is not None:
            return self._schedule_timers
        async with self._schedule_timers_lock:
            if self._schedule_timers is None:
                self._schedule_timers = await self._factories.schedule_timers(self._settings)
        return self._schedule_timers

    def lend_access(self, access: AccessService) -> None:
        """Make the SDK's retrieval check access through ``access``, which its lender closes.

        Raises:
            HarborInvariantError: The SDK is already built, and may have opened its own pool.
        """
        if self._retrieval_runtime is not None:
            raise HarborInvariantError("lend the access service before the SDK is built")
        self._access = access

    def runtime_sdk(self) -> HarborRAG:
        """Build the SDK once, telling chat about tenant catalogs if any are wired.

        The factory takes the settings and the lent access service -- the catalog and the
        secret store are neither -- so those two are handed to the SDK right after it is
        constructed and before any turn can reach it.
        """
        if self._retrieval_runtime is None:
            self._retrieval_runtime = self._factories.retrieval_runtime(
                self._settings, self._access
            )
            if self._tenant_models is not None:
                self._retrieval_runtime.configure_tenant_models(self._tenant_models)
        return self._retrieval_runtime

    async def readable_documents(
        self, scope: AccessScope, document_ids: Collection[DocumentId]
    ) -> frozenset[DocumentId]:
        """Return which of the documents ``scope`` may read now.

        A lent access service answers alone, so reading stored answers needs no search
        store. Without one the SDK's retrieval answers, which opens them all.

        Args:
            scope: Everything the caller may read, from the key check of this request.
            document_ids: Documents to look up.

        Returns:
            The readable ones among ``document_ids``.

        Raises:
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        if self._access is not None:
            return await self._access.readable_documents(scope, document_ids)
        return await self.runtime_sdk().retrieval.readable_documents(scope, document_ids)

    async def task_registry(self) -> TaskRegistry:
        """Return the task registry, connecting on first use."""
        if self._task_registry is not None:
            return self._task_registry
        async with self._task_registry_lock:
            if self._task_registry is None:
                self._task_registry = await self._factories.task_registry(self._settings)
        return self._task_registry

    async def public_task_store(self) -> PublicTaskStore:
        """Return the task registry as the public task store."""
        return await self.task_registry()

    def connection_removal(self) -> ConnectionRemoval:
        """Return the stores connection removals use, built on first use."""
        if self._connection_removal is None:
            self._connection_removal = ConnectionRemoval(self._settings)
        return self._connection_removal

    def event_bus(self) -> EventBusPort:
        """Return the event bus, created on first use."""
        if self._event_bus is None:
            self._event_bus = self._factories.event_bus()
        return self._event_bus

    async def aclose(self) -> None:
        """Close every resource that was created, then report any failures together.

        Temporal clients (the ingestion gateway, the schedule backend and the schedule
        timers) expose no close; their connections end with the process. Every close runs
        even when another fails, so one failing resource cannot keep its siblings from
        releasing.

        Raises:
            ExceptionGroup: One or more resources failed to close.
        """
        closers = [
            resource
            for resource in (
                self._retrieval_runtime.aclose if self._retrieval_runtime else None,
                self._task_registry.close if self._task_registry else None,
                self._connection_removal.aclose if self._connection_removal else None,
            )
            if resource is not None
        ]
        results = await asyncio.gather(
            *(close() for close in closers),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, Exception)]
        if errors:
            raise ExceptionGroup("application resource close failed", errors)
