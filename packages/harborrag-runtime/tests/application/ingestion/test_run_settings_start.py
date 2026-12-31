"""The app's start and recovery paths pin run settings once and never re-resolve them."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from runtime_ingestion.connection_support import project_row

from harborrag_core.config_store import SettingsLevel, SettingsSnapshot, resolve_effective
from harborrag_core.domain.connection import ConnectionBuilder
from harborrag_core.ingestion import IngestionTask, IngestionTaskState
from harborrag_core.ingestion.run_contracts import RunSettings, SourceSubmission
from harborrag_core.testing.control_plane_fakes import (
    FakeConnectionRepository,
    FakeConnectionRevisionRepository,
    FakeProjectRepository,
)
from harborrag_engine.ingestion.recovery import source_from_task
from harborrag_runtime.application.ingestion.connection_sources import ConnectionSourceInputBuilder
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config_store.defaults import registry_for

pytestmark = pytest.mark.unit


class _Provider:
    def __init__(self) -> None:
        self.effective = AsyncMock(side_effect=self._effective)

    async def _effective(self, tenant_id: str, level: SettingsLevel):  # noqa: ANN202
        snapshot = SettingsSnapshot(
            tenant_id, 4, {"connection:default/docs": {"chunking.max_tokens": 256}}
        )
        return resolve_effective(registry_for(RuntimeSettings()), snapshot, level)


async def _builder(provider: _Provider | None) -> ConnectionSourceInputBuilder:
    connections = FakeConnectionRepository()
    await connections.put(
        ConnectionBuilder.for_new(tenant_id="tenant-1", project_id="default", connection_id="docs")
        .source_type("local")
        .source_key("docs")
        .config({"source_path": "/data/sources"})
        .build()
    )
    default = project_row()
    plane: Any = SimpleNamespace(
        connections=connections,
        projects=FakeProjectRepository({default.id: default}),
        connection_revisions=FakeConnectionRevisionRepository(),
        config=provider,
    )
    return ConnectionSourceInputBuilder(lambda: plane, prepare=lambda *args, **kwargs: None)  # type: ignore[arg-type,return-value]


_SUBMISSION = SourceSubmission(
    task_id="run-1", tenant_id="tenant-1", connector_name="docs", connection_id="docs"
)


@pytest.mark.asyncio
async def test_start_resolves_the_connection_run_settings() -> None:
    """A start pins the run settings of the connection it resolves."""
    resolved = await (await _builder(_Provider())).resolve(_SUBMISSION)

    assert resolved.run_settings == RunSettings("rev_4", chunk_max_tokens=256)


@pytest.mark.asyncio
async def test_start_without_a_config_provider_pins_nothing() -> None:
    """A start without a config provider pins no run settings."""
    resolved = await (await _builder(None)).resolve(_SUBMISSION)

    assert resolved.run_settings is None


@pytest.mark.asyncio
async def test_recovery_restores_pinned_settings() -> None:
    """Recovery restores the pinned settings from the task row and never resolves them again."""
    provider = _Provider()
    pinned = RunSettings("rev_4", chunk_max_tokens=256, max_attempts=2)
    task = IngestionTask(
        task_id="run-1",
        source_scope_id="scope",
        status=IngestionTaskState.FAILED,
        request={
            "tenant_id": "tenant-1",
            "connector_name": "docs",
            "connector_type": "local",
            "connection_id": "docs",
            "source_scope_id": "scope",
            "configuration_fingerprint": "fp",
            "settings_revision": "rev_4",
            "run_settings": pinned.to_json(),
            "processing": {
                "parser_profile": "p",
                "normalizer_version": "n",
                "chunk_strategy": "c",
                "dense_encoder_profile": "d",
                "sparse_encoder_profile": "s",
                "graph_projection_version": "g",
            },
            "query": {},
        },
    )

    prepared = source_from_task(task)

    provider.effective.assert_not_called()
    assert prepared.run_settings == pinned
    assert (
        source_from_task(
            task.model_copy(update={"request": {**task.request, "run_settings": None}})
        ).run_settings
        is None
    )


def test_recovery_runs_at_the_pinned_document_concurrency() -> None:
    """Recovery runs at the document concurrency the run pinned."""
    task = _stored_task(RunSettings("rev_4", document_concurrency=2))

    assert source_from_task(task).document_concurrency == 2


def test_recovery_without_a_pinned_concurrency_keeps_the_default() -> None:
    """Recovery without a pinned concurrency keeps the default of 8."""
    task = _stored_task(RunSettings("rev_4", chunk_max_tokens=256))

    assert source_from_task(task).document_concurrency == 8


def test_recovery_runs_at_the_pinned_batch_size() -> None:
    """Recovery runs at the batch size the run pinned."""
    task = _stored_task(RunSettings("rev_4", batch_size=100))

    assert source_from_task(task).batch_size == 100


def test_recovery_without_a_pinned_batch_size_keeps_the_default() -> None:
    """Recovery without a pinned batch size keeps the default of 200."""
    task = _stored_task(RunSettings("rev_4", chunk_max_tokens=256))

    assert source_from_task(task).batch_size == 200


def _stored_task(pinned: RunSettings) -> IngestionTask:
    return IngestionTask(
        task_id="run-1",
        source_scope_id="scope",
        status=IngestionTaskState.PENDING,
        request={
            "tenant_id": "tenant-1",
            "connector_name": "docs",
            "connector_type": "local",
            "connection_id": "docs",
            "source_scope_id": "scope",
            "configuration_fingerprint": "fp",
            "settings_revision": pinned.settings_revision,
            "actor": "u_alex",
            "actor_type": "user",
            "run_settings": pinned.to_json(),
            "processing": {
                "parser_profile": "p",
                "normalizer_version": "n",
                "chunk_strategy": "c",
                "dense_encoder_profile": "d",
                "sparse_encoder_profile": "s",
                "graph_projection_version": "g",
            },
            "query": {},
        },
    )
