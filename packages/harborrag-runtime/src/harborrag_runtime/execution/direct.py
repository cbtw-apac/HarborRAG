"""Inline ingestion executor for the SDK's ``direct`` execution mode.

The executor owns one ingestion runtime. A lock serializes its startup, runs
and shutdown, so a failed start never leaves a half-built runtime in use.
"""

from __future__ import annotations

import asyncio
import contextlib

from harborrag_core.ingestion import IngestionTaskState
from harborrag_core.invariants import HarborInvariantError
from harborrag_engine.ingestion.chunking import ChunkingConfig, ChunkStrategy
from harborrag_runtime.composition.connection_stores import migrate_control_plane
from harborrag_runtime.config.connectors.importing import import_connectors_once
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.contracts import IngestionRequest, IngestionResult
from harborrag_runtime.errors import WorkflowRunAlreadyStartedError
from harborrag_runtime.execution.source_conversion import to_source_request
from harborrag_runtime.execution.submission import (
    build_ingestion_input,
    resolve_request_connection,
)
from harborrag_runtime.ingestion.composition import IngestionRuntime
from harborrag_runtime.ingestion.runtime_builder import build_ingestion_runtime

_TERMINAL_TASK_STATES = frozenset(
    {
        IngestionTaskState.COMPLETED,
        IngestionTaskState.PARTIAL,
        IngestionTaskState.FAILED,
        IngestionTaskState.CANCELLED,
    }
)


class DirectIngestionExecutor:
    """Run source ingestion inline through the production use-case graph.

    Args:
        settings: Runtime settings the ingestion runtime is built from.
        chunking_config: Chunking profiles the runtime is built with, when they replace
            those of ``chunking.yaml``. Must match the workers' so that the submitted
            processing identity is the one they accept.
        chunking_strategies: Extra chunking strategies the runtime is built with.
    """

    def __init__(
        self,
        settings: RuntimeSettings,
        *,
        chunking_config: ChunkingConfig | None = None,
        chunking_strategies: tuple[ChunkStrategy, ...] = (),
    ) -> None:
        self._settings = settings
        self._chunking_config = chunking_config
        self._chunking_strategies = tuple(chunking_strategies)
        self._runtime: IngestionRuntime | None = None
        self._runtime_started = False
        self._lifecycle_lock = asyncio.Lock()
        self._imported = False

    async def start(self) -> None:
        """Build and start the ingestion runtime unless it is already running."""
        async with self._lifecycle_lock:
            if self._runtime_started:
                return
            await self._rebuild_runtime()
            await self._connect_runtime()

    async def run(self, request: IngestionRequest) -> IngestionResult:
        """Run one ingestion in this process and return its outcome.

        Without ``start``, the runtime is built for this run. If resolving the
        connection or building the connector then fails, that runtime is closed
        and the original error is raised. A ``ConnectionNotFoundError`` or
        ``ConnectorConfigurationError`` passes through, and
        ``WorkflowRunAlreadyStartedError`` means the run ID belongs to a finished run.

        Args:
            request: The run to execute.

        Returns:
            The run's final counts, including the items it skipped.
        """
        async with self._lifecycle_lock:
            fresh = not self._runtime_started
            if fresh:
                await self._rebuild_runtime()
            runtime = self._runtime
            if runtime is None or runtime.connection_resolver is None:
                raise HarborInvariantError("self._runtime must not be None here")
            try:
                await self._import_connectors_once(runtime)
                connection = await resolve_request_connection(runtime.connection_resolver, request)
                source = build_ingestion_input(
                    self._settings,
                    request,
                    connection=connection,
                    chunking_config=self._chunking_config,
                    chunking_strategies=self._chunking_strategies,
                )
                connector = await runtime.connector(
                    tenant_id=source.tenant_id,
                    task_id=source.task_id,
                    configuration_fingerprint=source.configuration_fingerprint,
                    run_settings=source.run_settings,
                )
            except Exception:
                if fresh:
                    with contextlib.suppress(Exception):
                        await self._close_runtime()
                raise
            if fresh:
                await self._connect_runtime()
        await _reject_finished_run(runtime, source.task_id)
        source_request = to_source_request(source)
        outcome = await runtime.sources.ingest(source_request, connector)
        return IngestionResult(
            task_id=outcome.task_id,
            status=outcome.status.value,
            discovered=outcome.discovered,
            published=outcome.published,
            unchanged=outcome.unchanged,
            failed=outcome.failed,
            skipped=outcome.skipped,
        )

    async def _import_connectors_once(self, runtime: IngestionRuntime) -> None:
        """Migrate the control database, then import ``connectors.yaml`` if it never ran."""
        stores = runtime.connection_stores
        if stores is None or self._imported:
            return
        await asyncio.to_thread(migrate_control_plane, self._settings)
        await import_connectors_once(
            self._settings.connector_config_path,
            tenant_id=self._settings.tenant_id,
            projects=stores.projects,
            connections=stores.connections,
            settings=stores.settings,
        )
        self._imported = True

    async def _rebuild_runtime(self) -> None:
        await self._close_runtime()
        self._runtime = build_ingestion_runtime(
            self._settings,
            chunking_config=self._chunking_config,
            chunking_strategies=self._chunking_strategies,
        )

    async def _connect_runtime(self) -> None:
        """Start the built runtime, and close it again if startup fails."""
        if self._runtime is None:
            raise HarborInvariantError("self._runtime must not be None here")
        try:
            await self._runtime.start()
        except BaseException as startup_error:
            try:
                await self._close_runtime()
            except BaseException as cleanup_error:
                raise BaseExceptionGroup(
                    "direct ingestion startup and cleanup failed",
                    [startup_error, cleanup_error],
                ) from None
            raise
        self._runtime_started = True

    async def aclose(self) -> None:
        """Close the runtime. Safe to call more than once."""
        async with self._lifecycle_lock:
            await self._close_runtime()

    async def _close_runtime(self) -> None:
        self._runtime_started = False
        if self._runtime is not None:
            await self._runtime.close()
            self._runtime = None


async def _reject_finished_run(runtime: IngestionRuntime, task_id: str) -> None:
    """Refuse a run ID whose task already finished.

    Without this check the reused ID would surface as an invalid state
    transition from deep inside the run.
    """
    existing = await runtime.control.tasks.get(task_id)
    if existing is not None and existing.status in _TERMINAL_TASK_STATES:
        raise WorkflowRunAlreadyStartedError(
            f"run id {task_id!r} already used ({existing.status.value})"
        )
