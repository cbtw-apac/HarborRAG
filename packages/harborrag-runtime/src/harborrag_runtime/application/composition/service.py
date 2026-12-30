"""Application use cases backed by provider-neutral runtime gateways."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import cast, override

from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.contracts.events import HarborEvent, event_prefix
from harborrag_core.domain.hidden_rows import HiddenRows
from harborrag_core.ports.events import EventBusPort
from harborrag_core.ports.source_freshness import SourceFreshnessReport
from harborrag_engine.chat.scope import ControlPlaneConnectionCatalog
from harborrag_engine.control_plane.connection_views import IngestionLinks
from harborrag_engine.ingestion.failure_inbox import FailureInboxService
from harborrag_engine.ingestion.operations import IngestionOperations
from harborrag_engine.ingestion.presenters import STATUS_NAMES, TERMINAL_STATES
from harborrag_engine.security import AccessService
from harborrag_runtime.composition import CompositionRoot, ControlPlaneRepositories
from harborrag_runtime.config.connectors.importing import (
    ConnectionImportService,
    import_connectors_once,
)
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config_store.defaults import registry_for
from harborrag_runtime.memory.administration import MemoryAdministrationService
from harborrag_runtime.memory.directory import ConversationDirectoryService
from harborrag_runtime.memory.locks import SessionLocks
from harborrag_runtime.memory.projects import project_lookup
from harborrag_runtime.temporal.optional import load_temporal_attribute

from ..chat import ChatApplicationService, ChatClientMixin
from ..control_plane.connections import ConnectionService
from ..control_plane.effect_recovery import (
    EFFECT_RECOVERY_LEASE_NAME,
    EFFECT_RECOVERY_LEASE_TTL_SECONDS,
    recover_pending_control_plane_effects,
)
from ..control_plane.projects import ProjectService
from ..control_plane.schedules import ConnectionScheduleService
from ..control_plane.settings_import import SeedOutcome, SettingsImporter, seed_settings_once
from ..control_plane.settings_service import SettingsService
from ..control_plane.tenants import hidden_rows, tenant_has_data, tenants_with_data
from ..errors import failure_response
from ..ingestion.client import PublicIngestionClientMixin
from ..ingestion.connection_sources import ConnectionSourceInputBuilder
from ..ingestion.direct import DirectIngestionClientMixin, DirectIngestionOperations
from ..ingestion.follower import IngestionFollower
from ..ingestion.ports import PublicTaskStore, SourceInputBuilder
from ..ingestion.progress_bridge import (
    LEASE_NAME,
    LEASE_TTL_SECONDS,
    RUN_COMPLETED,
    STREAMED_EVENTS,
    sync_ingestion_progress,
    sync_run,
)
from ..ingestion.service import IngestionApplicationService
from ..ingestion.starter import IngestionStarter
from ..memory import (
    ConversationSessionService,
    MemoryAdminClientMixin,
    conversation_memory,
    long_term_memories,
    long_term_memory_index,
    model_usage_records,
)
from ..ports import BaseAppService
from ..scheduling.service import ScheduleApplicationService
from ..schemas import AppResponse
from ..search import SearchClientMixin
from .factories import AppServiceFactories
from .resources import AppResources

REMOVAL_RECOVERY_LEASE_NAME = "connection_removal_recovery"

logger = logging.getLogger("harborrag.runtime.application.composition.service")


class AppService(
    ChatClientMixin,
    SearchClientMixin,
    MemoryAdminClientMixin,
    PublicIngestionClientMixin,
    DirectIngestionClientMixin,
    BaseAppService,
):
    """Application service that keeps transport concerns outside the ingestion execution path.

    Each process holds a random instance ID, stable for its lifetime, that identifies it as a
    lease holder to the ingestion progress bridge and the recovery loops.

    Args:
        composition: Runtime composition root that owns the repositories and gateways.
        settings: Runtime settings; read from the environment when omitted.
        factories: Overrides for the ingestion description, source preparation and
            gateway factories; production defaults when omitted.
    """

    def __init__(
        self,
        composition: CompositionRoot,
        settings: RuntimeSettings | None = None,
        *,
        factories: AppServiceFactories | None = None,
    ) -> None:
        self._composition = composition
        self._settings = settings or RuntimeSettings()
        self._instance_id = uuid.uuid4().hex
        selected = factories or AppServiceFactories()
        self._runtime_config = selected.ingestion_description(self._settings)
        connection_sources = ConnectionSourceInputBuilder(
            self._control_plane, selected.source_preparation
        )
        self._source_input_builder: SourceInputBuilder = (
            selected.source_input_builder or connection_sources
        )
        self._resources = AppResources(
            self._settings,
            factories=selected,
            composition=composition,
        )
        self._public_ingestions = IngestionApplicationService(
            self._settings,
            client_provider=self._resources.runtime_client,
            task_store_provider=self._resources.public_task_store,
            source_input_builder=self._source_input_builder,
            expected_processing=(
                connection_sources.expected_processing
                if selected.source_input_builder is None
                else None
            ),
        )
        self._schedules = ScheduleApplicationService(
            self._settings,
            backend_provider=self._resources.schedule_backend,
            source_input_builder=self._source_input_builder,
        )
        memory = conversation_memory(self._composition)
        memories = long_term_memories(self._composition)
        index = long_term_memory_index(self._composition)
        projects = project_lookup(self._composition)
        usage = model_usage_records(self._composition)
        self._sessions = ConversationSessionService(memory)
        locks = SessionLocks(memory)
        self._memory_admin = MemoryAdministrationService(
            conversations=memory,
            memories=memories,
            index=index,
            pending_effects=getattr(
                getattr(composition, "control_plane", None), "pending_effects", None
            ),
        )
        self._conversation_directory = ConversationDirectoryService(memory, self._memory_admin)
        self._document_lookup = self._resources.readable_documents
        self._chat = ChatApplicationService(
            self._resources.runtime_sdk,
            self._settings,
            memory=memory,
            locks=locks,
            projects=projects,
            usage=usage,
            config=getattr(getattr(composition, "control_plane", None), "config", None),
            catalog=ControlPlaneConnectionCatalog(
                lambda: self._control_plane().connections, self._resources.task_registry
            ),
        )
        self._direct = DirectIngestionOperations(self._resources.runtime_sdk)
        self._search_runtime = self._resources.runtime_sdk
        control_plane = composition.control_plane
        access_admin = None if control_plane is None else control_plane.access_admin
        grants_naming = None if access_admin is None else access_admin.grants_naming
        self._connection_service = ConnectionService(
            control_plane=self._control_plane,
            runs=self._resources.task_registry,
            ingestions=self._public_ingestions,
            removal=self._resources.connection_removal,
            destination_policy=DestinationPolicy.from_environ(),
            instance_id=self._instance_id,
            settings=self._settings,
            schedule_removal=lambda key: self._schedule_service.remove_for_connection(key),
            grants_naming=grants_naming,
        )
        self._ingestion_operations = IngestionOperations(
            connections=lambda: self._control_plane().connections,
            runs=self._resources.task_registry,
            actions=self._public_ingestions,
            links=IngestionLinks(
                temporal_ui_url=self._settings.temporal_ui_url,
                temporal_namespace=self._settings.temporal_namespace,
                grafana_url=self._settings.grafana_url,
            ),
        )
        self._failure_inbox = FailureInboxService(
            connections=lambda: self._control_plane().connections,
            runs=self._resources.task_registry,
            actions=self._public_ingestions,
        )
        self._project_service = ProjectService(
            control_plane=self._control_plane,
            runs=self._resources.task_registry,
            connections=self._connection_service,
            grants_naming=grants_naming,
        )
        self._ingestion_starter = IngestionStarter(
            projects=self._project_service,
            connections=self._connection_service,
            runs=self._ingestion_operations,
        )
        self._schedule_service = ConnectionScheduleService(
            control_plane=self._control_plane,
            runs=self._resources.task_registry,
            starter=self._ingestion_starter,
            timers=self._resources.schedule_timers,
        )
        self._ingestion_follower = IngestionFollower(
            runs=self._ingestion_operations, events=self.stream_ingestion_events
        )
        settings_registry = registry_for(self._settings)
        self._settings_service = SettingsService(
            control_plane=self._control_plane, registry=settings_registry
        )
        self._settings_importer = SettingsImporter(
            control_plane=self._control_plane, registry=settings_registry
        )

    @property
    def runtime_settings(self) -> RuntimeSettings:
        """The runtime settings the service was composed from."""
        return self._settings

    @override
    def lend_access(self, access: AccessService) -> None:
        """Check access in search and chat through ``access``, which its lender closes.

        Without it, retrieval opens an access pool of its own.

        Args:
            access: The access service that checks the API's keys.

        Raises:
            HarborInvariantError: Search or chat already built its runtime.
        """
        self._resources.lend_access(access)

    @property
    def default_tenant_id(self) -> str:
        """Tenant ``HARBORRAG_TENANT_ID`` names, for callers that send no tenant."""
        return self._settings.tenant_id

    @property
    def ingestion_operations(self) -> IngestionOperations:
        """Run reads behind the ``/v1/admin/ingestions`` routes."""
        return self._ingestion_operations

    @property
    def ingestion_starter(self) -> IngestionStarter:
        """Starts the ingestions behind ``POST /v1/admin/ingestions``."""
        return self._ingestion_starter

    @property
    def ingestion_follower(self) -> IngestionFollower:
        """Follows the run events behind ``/v1/admin/ingestions/{ingestion_id}/events``."""
        return self._ingestion_follower

    @property
    def failure_inbox(self) -> FailureInboxService:
        """Failure inbox behind the ``/v1/admin/failures`` routes."""
        return self._failure_inbox

    @property
    def connection_service(self) -> ConnectionService:
        """Connection use cases behind the ``/v1/admin`` connection routes."""
        return self._connection_service

    @property
    def settings_service(self) -> SettingsService:
        """Runtime settings use cases behind the ``/v1/admin/settings`` routes."""
        return self._settings_service

    @property
    def settings_importer(self) -> SettingsImporter:
        """Settings file import, export and seeding."""
        return self._settings_importer

    @property
    def project_service(self) -> ProjectService:
        """Project use cases behind the ``/v1/admin/projects`` routes."""
        return self._project_service

    @property
    def schedule_service(self) -> ConnectionScheduleService:
        """Schedule use cases behind the ``/v1/admin/schedules`` routes."""
        return self._schedule_service

    @override
    async def run_schedule_slots(self) -> None:
        """Run the worker that fires schedule slots in this process until cancelled.

        Slots start runs through ``POST /v1/admin/ingestions``, which only the API
        composes, so their worker runs here and not on the ingestion worker.

        Raises:
            RuntimeConnectionError: Temporal cannot be reached; the caller retries.
        """
        serve = cast(  # the loader returns object; the module defines this coroutine function
            "Callable[[RuntimeSettings, ConnectionScheduleService], Awaitable[None]]",
            load_temporal_attribute(
                "harborrag_runtime.temporal.schedule_slots", "serve_schedule_slots"
            ),
        )
        await serve(self._settings, self._schedule_service)

    @override
    async def import_connectors_once(self) -> int:
        """Import ``connectors.yaml`` on the first start of a fresh install."""
        control_plane = self._control_plane()
        plan = await import_connectors_once(
            self._settings.connector_config_path,
            tenant_id=self._settings.tenant_id,
            projects=control_plane.projects,
            connections=control_plane.connections,
            settings=control_plane.settings,
        )
        if plan is not None:
            return len(plan.writes)
        if not self._settings.refresh_connector_environment:
            return 0
        importer = ConnectionImportService(
            projects=control_plane.projects, connections=control_plane.connections
        )
        return await importer.refresh_environment(
            self._settings.connector_config_path, tenant_id=self._settings.tenant_id
        )

    @override
    async def seed_settings_once(self) -> SeedOutcome:
        """Seed ``config/settings.yaml`` into an empty settings log, else report drift."""
        return await seed_settings_once(
            self._settings_importer,
            self._settings.settings_seed_path,
            tenant_id=self._settings.tenant_id,
        )

    @override
    async def resume_connection_removals(self) -> int:
        """Finish removals a previous process left running; one API process at a time."""
        acquired = await self._control_plane().leases.try_acquire(
            REMOVAL_RECOVERY_LEASE_NAME,
            self._instance_id,
            ttl_seconds=EFFECT_RECOVERY_LEASE_TTL_SECONDS,
        )
        if not acquired:
            return 0
        return await self._connection_service.resume_deletions() + (
            await self._project_service.resume_deletions()
        )

    def _control_plane(self) -> ControlPlaneRepositories:
        """Return the control-plane repositories, or fail when no database is configured."""
        control_plane = self._composition.control_plane
        if control_plane is None:
            raise HarborUnavailableError("control-plane database is not configured")
        return control_plane

    def health(self) -> AppResponse:
        """Report whether the composition's runtime diagnostics say it is ready."""
        diagnostics = self._composition.diagnostics()
        runtime = diagnostics.get("runtime")
        ready = bool(runtime.get("ready")) if isinstance(runtime, dict) else False
        return AppResponse(
            ok=ready,
            data={"diagnostics": diagnostics},
            error=None if ready else "runtime not ready",
        )

    async def runtime_health(self) -> AppResponse:
        """Probe the ingestion runtime within its health timeout; failures become an envelope."""
        try:
            async with asyncio.timeout(self._runtime_config.health_timeout_seconds):
                client = await self._resources.runtime_client()
                ready = await client.health()
            return AppResponse(
                ready,
                {
                    "runtime": {
                        "provider": self._runtime_config.provider,
                        "ready": ready,
                        **self._runtime_config.details,
                    }
                },
                None if ready else "Ingestion workflow service is not ready",
            )
        except Exception as exc:  # noqa: BLE001 - service returns a stable error envelope
            return failure_response(logger, exc, "check ingestion runtime health")

    async def tenants_with_data(self) -> list[str]:
        """List the tenants holding a project or a connection."""
        return await tenants_with_data(self._control_plane())

    async def hidden_rows(self) -> tuple[HiddenRows, ...]:
        """Count the stored rows that no listing shows, by table."""
        return await hidden_rows(self._control_plane())

    async def tenant_has_data(self, tenant_id: str) -> bool:
        """Whether the tenant holds a project, a connection or a saved settings revision."""
        return await tenant_has_data(self._control_plane(), tenant_id)

    @override
    async def source_freshness(self, *, limit: int) -> SourceFreshnessReport:
        """Read every tenant's source freshness, stalest first, for the operator metrics.

        Args:
            limit: The most sources to return.

        Returns:
            The sources read and how many exist in all.

        Raises:
            HarborUnavailableError: No control database or freshness reader is configured,
                or the database cannot be read in time.
        """
        reader = self._control_plane().source_freshness
        if reader is None:
            raise HarborUnavailableError("source freshness reader is not configured")
        return await reader.source_freshness(limit=limit)

    @override
    async def sync_declared_schedules(self) -> dict[str, int] | None:
        """Reconcile the declared schedules into the schedule engine; ``None`` when it has none."""
        return await self._schedules.sync_declared()

    @override
    async def recover_pending_control_plane_effects(self, *, limit: int = 100) -> int:
        """Drain the durable secret-retirement/audit-logging outbox to its end, once.

        Gated by the same DB-backed lease pattern as sync_ingestion_progress:
        when the API runs as more than one process, only the lease holder
        drains the queue this pass -- every other instance's pass is a
        no-op, so two processes never replay the same pending effect at
        once (which could double-log the same activity entry). ``limit`` is the
        page size, and the lease is renewed before every effect: a pass that
        lost it stops there.
        """

        async def still_leader() -> bool:
            return await self._control_plane().leases.try_acquire(
                EFFECT_RECOVERY_LEASE_NAME,
                self._instance_id,
                ttl_seconds=EFFECT_RECOVERY_LEASE_TTL_SECONDS,
            )

        if not await still_leader():
            return 0
        return await recover_pending_control_plane_effects(
            self._control_plane(),
            limit=limit,
            still_leader=still_leader,
            erasure_handler=self._memory_admin.recover_erasure,
            connection_busy=self._connection_service.connection_busy,
        )

    @override
    async def sync_ingestion_progress(self) -> int:
        """One poll tick fanning active tasks' progress out via the event bus.

        Gated by a DB-backed lease (single-API-process deployment constraint,
        see deploy/README.md): when the API runs as more than one process,
        only the instance currently holding the lease ticks -- every other
        instance's tick is a no-op, so their progress bridges never race each
        other into double-appending the same task's event log.

        This upfront acquire only proves ownership at this instant, not for
        the tick's whole duration -- list_active() is paginated, so with
        enough active tasks a tick can run long enough to outlive the
        lease's ttl. ``still_leader`` re-runs this same try_acquire (renewing
        the ttl) before every page sync_ingestion_progress reads, so a tick
        that overruns loses the lease and stops instead of continuing to
        write alongside whichever process took over next.
        """
        acquired = await self._control_plane().leases.try_acquire(
            LEASE_NAME, self._instance_id, ttl_seconds=LEASE_TTL_SECONDS
        )
        if not acquired:
            return 0
        store = await self._resources.public_task_store()

        async def still_leader() -> bool:
            return await self._control_plane().leases.try_acquire(
                LEASE_NAME, self._instance_id, ttl_seconds=LEASE_TTL_SECONDS
            )

        return await sync_ingestion_progress(
            store,
            self._resources.event_bus(),
            still_leader=still_leader,
        )

    async def stream_ingestion_events(
        self, task_id: str, *, after_seq: int | None = None
    ) -> AsyncGenerator[HarborEvent, None]:
        """Backlog replay then a live tail of a task's events, ending after ``run.completed``.

        ``after_seq`` resumes a reconnecting client (Last-Event-ID) after its last-seen
        sequence. The backlog is read in pages until a short page arrives. The stream
        subscribes before reading it so nothing published in between is dropped; an event
        delivered by both is yielded once, so sequences only increase.

        The stream finishes a run itself: after the backlog and on every idle check it
        re-reads the run, and if the run ended without a stored ``run.completed`` it appends
        one (at most once across streams and replicas) and replays it. A watcher therefore
        never depends on the progress bridge having seen the run end.

        ``live`` is closed in a ``finally`` so an abandoned caller deterministically
        unsubscribes instead of waiting for the event bus's GC finalizer.
        """
        task = await self._public_ingestions.get_task(task_id)
        store = await self._resources.public_task_store()
        bus = self._resources.event_bus()
        terminal_names = {STATUS_NAMES[state] for state in TERMINAL_STATES}
        live = None if task["status"] in terminal_names else bus.subscribe(event_prefix(task_id))
        cursor = _StreamCursor(task_id, after_seq)
        tail = None if live is None else _LiveTail(live)
        check_ended = True
        try:
            async for event in _backlog(store, cursor):
                yield event
            while not cursor.done:
                if check_ended and await _complete_if_ended(store, bus, task_id):
                    async for event in _backlog(store, cursor):
                        yield event
                    return
                if tail is None:
                    return
                live_event = await tail.next(_END_CHECK_SECONDS)
                check_ended = live_event is None
                if live_event is not None:
                    async for event in _deliver(store, cursor, live_event):
                        yield event
        finally:
            if tail is not None:
                await tail.close()

    @override
    async def start_config_provider(self) -> None:
        """Start the composition's configuration provider."""
        await self._composition.start()

    @override
    async def aclose(self) -> None:
        """Close the connection service, resources and composition in turn."""
        try:
            await self._connection_service.aclose()
        finally:
            try:
                await self._resources.aclose()
            finally:
                await self._composition.aclose()


_END_CHECK_SECONDS = 2.0
_REPLAY_PAGE_LIMIT = 500


class _LiveTail:
    """A live subscription read with a timeout that never cancels the subscription itself."""

    def __init__(self, live: AsyncGenerator[HarborEvent, None]) -> None:
        self._live = live
        self._pending: asyncio.Future[HarborEvent] | None = None

    async def next(self, timeout_seconds: float) -> HarborEvent | None:
        """Return the next live event, or ``None`` when none arrived within the timeout."""
        if self._pending is None:
            self._pending = asyncio.ensure_future(anext(self._live))
        done, _ = await asyncio.wait({self._pending}, timeout=timeout_seconds)
        if not done:
            return None
        event, self._pending = self._pending.result(), None
        return event

    async def close(self) -> None:
        """Cancel the pending read, then close the subscription."""
        if self._pending is not None:
            self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)
        await self._live.aclose()


class _StreamCursor:
    """Where a run's event stream stands: the last sequence seen and whether it has ended."""

    def __init__(self, task_id: str, after_seq: int | None) -> None:
        self.last_seq = after_seq
        self.done = False
        self._completed = f"{event_prefix(task_id)}{RUN_COMPLETED}"
        self.task_id = task_id

    def take(self, event: HarborEvent) -> bool:
        """Advance past ``event``; return whether it should be sent.

        ``run.completed`` is always sent once, whatever its sequence, because a duplicate with
        a higher sequence can overtake it. Only the four explorer events are sent.
        """
        if event.name == self._completed:
            first = not self.done
            self.done = True
            self._advance(event)
            return first
        if event.seq is not None and self.last_seq is not None and event.seq <= self.last_seq:
            return False
        self._advance(event)
        return event.name.removeprefix(event_prefix(self.task_id)) in STREAMED_EVENTS

    def skipped_before(self, event: HarborEvent) -> bool:
        """Whether stored events lie between the last one seen and ``event``."""
        return event.seq is not None and event.seq > (self.last_seq or 0) + 1

    def _advance(self, event: HarborEvent) -> None:
        if event.seq is not None and (self.last_seq is None or event.seq > self.last_seq):
            self.last_seq = event.seq


async def _deliver(
    store: PublicTaskStore, cursor: _StreamCursor, live_event: HarborEvent
) -> AsyncGenerator[HarborEvent, None]:
    """Yield ``live_event``, first reading back from the store any events the tail skipped."""
    if cursor.skipped_before(live_event):
        async for event in _backlog(store, cursor):
            yield event
    if cursor.take(live_event):
        yield live_event


async def _backlog(
    store: PublicTaskStore, cursor: _StreamCursor
) -> AsyncGenerator[HarborEvent, None]:
    """Yield the stored events past the cursor that should be sent, up to ``run.completed``."""
    async for event in _replay(store, cursor.task_id, cursor.last_seq):
        if cursor.take(event):
            yield event
        if cursor.done:
            return


async def _replay(
    store: PublicTaskStore, task_id: str, after_seq: int | None
) -> AsyncGenerator[HarborEvent, None]:
    """Yield the stored events after ``after_seq``, page by page until a short page."""
    cursor = after_seq
    while True:
        page = await store.list_task_events(task_id, after_seq=cursor, limit=_REPLAY_PAGE_LIMIT)
        for event in page:
            yield event
        if len(page) < _REPLAY_PAGE_LIMIT:
            return
        cursor = page[-1].seq


async def _complete_if_ended(store: PublicTaskStore, bus: EventBusPort, task_id: str) -> bool:
    """Store and publish the run's missing events when it has ended; whether it had."""
    task = await store.get(task_id)
    if task is None or task.status not in TERMINAL_STATES:
        return False
    await sync_run(store, bus, task)
    return True
