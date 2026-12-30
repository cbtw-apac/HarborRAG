"""Ingestion executor for the SDK's ``temporal`` execution mode.

Runs execute as durable Temporal workflows. This process only submits, waits
for and controls them, so it never holds an ingestion runtime.
"""

from __future__ import annotations

import asyncio

from harborrag_core.invariants import HarborInvariantError
from harborrag_engine.ingestion.chunking import ChunkingConfig, ChunkStrategy
from harborrag_runtime.composition.config_store import build_config_provider
from harborrag_runtime.composition.connection_stores import (
    ConnectionStores,
    build_connection_stores,
)
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config.temporal import TemporalRuntimeConfig
from harborrag_runtime.config_store import CachedConfigProvider
from harborrag_runtime.config_store.run_settings import RunSettingsResolver
from harborrag_runtime.contracts import (
    IngestionRequest,
    IngestionResult,
    IngestionStatus,
    IngestionTaskReference,
)
from harborrag_runtime.execution.submission import (
    build_ingestion_input,
    resolve_request_connection,
)
from harborrag_runtime.ingestion.connections import ConnectionResolver, SourceLabelResolver
from harborrag_runtime.temporal.client import IngestionTemporalClient
from harborrag_runtime.temporal.gateway import to_temporal_source
from harborrag_runtime.temporal.schemas import SourceIngestionInput


class TemporalIngestionExecutor:
    """Execute ingestion through durable Temporal workflows.

    Args:
        settings: Runtime settings with the Temporal target and the control database.
    """

    def __init__(
        self,
        settings: RuntimeSettings,
        *,
        chunking_config: ChunkingConfig | None = None,
        chunking_strategies: tuple[ChunkStrategy, ...] = (),
    ) -> None:
        """Keep the chunking inputs of the workers that run the submitted sources.

        The submitted processing identity must match the one those workers accept, so
        pass the same ``chunking_config`` and ``chunking_strategies`` they are built with.
        """
        self._settings = settings
        self._chunking_config = chunking_config
        self._chunking_strategies = tuple(chunking_strategies)
        self._client: IngestionTemporalClient | None = None
        self._stores: ConnectionStores | None = None
        self._config: CachedConfigProvider | None = None
        self._config_lock = asyncio.Lock()

    async def start(self) -> None:
        """Connect the Temporal client unless it is already connected."""
        if self._client is None:
            self._client = await IngestionTemporalClient.connect(
                TemporalRuntimeConfig.from_settings(self._settings)
            )

    async def _connected_client(self) -> IngestionTemporalClient:
        await self.start()
        if self._client is None:
            raise HarborInvariantError("Temporal client must be initialized after start")
        return self._client

    async def _input(self, request: IngestionRequest) -> SourceIngestionInput:
        """Resolve the request's connection and build its workflow input."""
        async with self._config_lock:
            if self._stores is None:
                self._stores = build_connection_stores(self._settings)
            if self._config is None:
                config = build_config_provider(
                    self._settings, engine=self._stores.engine, store=self._stores.config_store
                )
                await config.start()
                self._config = config
            stores, config = self._stores, self._config
        resolver = ConnectionResolver(
            stores.connections,
            stores.revisions,
            labels=SourceLabelResolver(stores.connections, stores.projects),
            run_settings=RunSettingsResolver(config),
        )
        connection = await resolve_request_connection(resolver, request)
        return to_temporal_source(
            build_ingestion_input(
                self._settings,
                request,
                connection=connection,
                chunking_config=self._chunking_config,
                chunking_strategies=self._chunking_strategies,
            )
        )

    async def submit(self, request: IngestionRequest) -> IngestionTaskReference:
        """Start a durable run without waiting for it.

        A ``ConnectionNotFoundError`` passes through when the request names no
        stored connection in its tenant, and a ``SourceMappingError`` when that
        connection maps to no project of its tenant. Neither starts a workflow.

        Args:
            request: The run to start.

        Returns:
            The run ID and the workflow that executes it.
        """
        client = await self._connected_client()
        reference = await client.start_ingestion(await self._input(request))
        return IngestionTaskReference(reference.run_id, reference.workflow_id)

    async def run(self, request: IngestionRequest) -> IngestionResult:
        """Start a durable run and wait for its result.

        Args:
            request: The run to start.

        Returns:
            The run's final counts, including the items it skipped.
        """
        await self.submit(request)
        client = await self._connected_client()
        result = await client.result(request.task_id)
        return IngestionResult(
            task_id=result.task_id,
            status=result.status,
            discovered=result.discovered,
            published=result.published,
            unchanged=result.unchanged,
            failed=result.failed,
            skipped=result.skipped,
        )

    async def status(self, task_id: str) -> IngestionStatus:
        """Return a run's workflow state, which carries no progress counts.

        Args:
            task_id: Run to read.

        Returns:
            The workflow's state and whether it is paused or being cancelled.
        """
        client = await self._connected_client()
        status = await client.get_status(task_id)
        return IngestionStatus(
            task_id=status.task_id,
            status=status.status,
            paused=status.paused,
            cancel_requested=status.cancel_requested,
        )

    async def pause(self, task_id: str) -> None:
        """Ask a run to stop before its next batch, letting started work finish."""
        client = await self._connected_client()
        await client.pause(task_id)

    async def resume(self, task_id: str) -> None:
        """Let a paused run start new batches again."""
        client = await self._connected_client()
        await client.resume(task_id)

    async def cancel(self, task_id: str) -> None:
        """Ask a run to stop at its next safe boundary, even while it is paused."""
        client = await self._connected_client()
        await client.cancel(task_id)

    async def aclose(self) -> None:
        """Drop the client, then close the config provider and connection stores."""
        self._client = None
        try:
            if self._config is not None:
                await self._config.aclose()
                self._config = None
        finally:
            if self._stores is not None:
                await self._stores.aclose()
                self._stores = None
