"""The per-document plan JSON carries the run's pinned settings."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from temporalio.exceptions import ApplicationError

from harborrag_adapters.repositories.object_store import (
    ARTIFACT_BUCKET,
    ImmutableArtifact,
    ImmutableArtifactReader,
    ImmutableArtifactWriter,
    MemoryObjectStore,
)
from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.ingestion.run_contracts import RunSettings
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_runtime.ingestion.observability import IngestionTelemetry
from harborrag_runtime.ingestion.source.plan import SourcePlanRepository
from harborrag_runtime.temporal.activity_observability import ActivityObservability
from runtime_ingestion.unit.source.test_plan import _planned

pytestmark = pytest.mark.unit

CONTEXT = StorageOperationContext.system(tenant_id="tenant-1")


@asynccontextmanager
async def _repository() -> AsyncIterator[SourcePlanRepository]:
    store = MemoryObjectStore()
    async with store:
        yield SourcePlanRepository(ImmutableArtifactWriter(store), ImmutableArtifactReader(store))


@pytest.mark.asyncio
async def test_plan_round_trip_keeps_run_settings() -> None:
    run = RunSettings("rev_4", chunk_max_tokens=256, document_concurrency=2)
    planned = _planned()
    planned = replace(planned, request=replace(planned.request, run_settings=run))
    async with _repository() as repository:
        reference = await repository.put(
            task_id="task-1", scan_id="scan-1", planned=(planned,), context=CONTEXT
        )
        (loaded,) = await repository.get(reference, context=CONTEXT)

    assert loaded.request.run_settings == run


@pytest.mark.asyncio
async def test_plan_without_run_settings_loads_none() -> None:
    async with _repository() as repository:
        reference = await repository.put(
            task_id="task-1", scan_id="scan-1", planned=(_planned(),), context=CONTEXT
        )
        payload = json.loads(await repository._reader.get(reference, context=CONTEXT))
    payload[0]["request"].pop("run_settings", None)

    (loaded,) = tuple(repository._load(item) for item in payload)

    assert loaded.request.run_settings is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"pdf_parser": "docling"},
        {"ocr_enabled": False},
        {"ocr_languages": ["vi"]},
        {"max_pdf_pages": 10},
        {},
    ],
)
async def test_read_persisted_legacy_plan(override: dict[str, object]) -> None:
    item = SourcePlanRepository._dump(_planned())
    request = item["request"]
    assert isinstance(request, dict)
    request["run_settings"] = {
        "settings_revision": "rev_1",
        "chunk_max_tokens": 256,
        "pdf_parser": None,
        "ocr_enabled": None,
        "ocr_languages": None,
        "max_pdf_pages": None,
        **override,
    }
    async with _repository() as repository:
        reference = await repository._writer.put(
            ImmutableArtifact(
                bucket=ARTIFACT_BUCKET,
                key="source-plans/task-1/scan-1.json",
                payload=json.dumps([item]).encode(),
                media_type="application/json",
                artifact_kind="source-dispatch-plan",
            ),
            context=CONTEXT,
        )
        if override:
            with pytest.raises(HarborValidationError, match="new ingestion"):
                await repository.get(reference, context=CONTEXT)
            activity = ActivityObservability(IngestionTelemetry())
            with (
                pytest.raises(ApplicationError) as failure,
                activity.boundary("PrepareRetryFailures"),
            ):
                await repository.documents(reference, context=CONTEXT)
            assert failure.value.non_retryable
            assert failure.value.type == "retired_parser_settings"
        else:
            (loaded,) = await repository.get(reference, context=CONTEXT)
            assert loaded.request.run_settings == RunSettings("rev_1", chunk_max_tokens=256)
