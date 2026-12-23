"""Workers pick the parser and chunker per run; no override keeps the boot objects."""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from temporalio.exceptions import ApplicationError

from harborrag_adapters.parsers import PageReaderDownError, ParserUnavailableError
from harborrag_core.chunking.tokenization import ApproximateTokenCounter
from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_core.domain.document import Document
from harborrag_core.domain.element import DocumentElement
from harborrag_core.domain.provenance import DocumentProvenance
from harborrag_core.ingestion import FailureCategory, SparseEncoderProfile
from harborrag_core.ingestion.run_contracts import RunSettings
from harborrag_engine.ingestion import (
    BM25SparseEncoder,
    ChunkRepresentationEncoder,
    RepresentationEncodingPolicy,
    RepresentationReuseService,
)
from harborrag_engine.ingestion.chunking import ChunkingRequest
from harborrag_engine.ingestion.release.materialization import DocumentMaterializationStages
from harborrag_runtime.config.chunking import default_chunking_settings
from harborrag_runtime.config.parsers import load_parser_catalog
from harborrag_runtime.ingestion.document.run_tools import RunTools
from harborrag_runtime.ingestion.failure_classification import ingestion_failure_classifier
from harborrag_runtime.ingestion.runtime_builder import build_default_chunker
from harborrag_runtime.temporal import ingestion_activities as activity_module
from harborrag_runtime.temporal.ingestion_activities import IngestionActivities

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[5]
CAP = 256


class _FakeEmbedClient:
    async def aembed(self, *, request: Any) -> Any:  # noqa: ANN401 - unused in these tests
        raise NotImplementedError


def _boot_representations(batch_size: int = 32) -> RepresentationReuseService:
    return RepresentationReuseService(
        ChunkRepresentationEncoder(
            _FakeEmbedClient(),
            BM25SparseEncoder(SparseEncoderProfile(profile_id="bm25-v1")),
            RepresentationEncodingPolicy(
                logical_model="embedding-model",
                dense_profile_id="dense-v1",
                dense_dimension=3,
                batch_size=batch_size,
            ),
        )
    )


def _run_tools(*, parsers: Any = None, build_chunker: Any = None) -> RunTools:
    chunking = default_chunking_settings()
    return RunTools(
        parser=cast(Any, object()),
        chunker=build_default_chunker(config=chunking.config),
        chunking=chunking,
        parsers=parsers or load_parser_catalog(REPO_ROOT / "config" / "ingestion" / "parsers.yaml"),
        build_chunker=build_chunker
        or (lambda config: build_default_chunker(config=config, refiner=chunking.refiner)),
        representations=_boot_representations(),
        build_representations=_boot_representations,
    )


def _canonical_document(paragraphs: int = 40) -> Document:
    sentence = "Rollback the deployment before draining the queue and notify the owners. "
    return Document(
        id="doc-1",
        title="Runbook",
        content=[
            DocumentElement(f"p{index}", "paragraph", sentence * 6) for index in range(paragraphs)
        ],
        content_type="page",
        provenance=DocumentProvenance(source="local_file"),
    )


@pytest.mark.parametrize("run", [None, RunSettings("rev_0")])
def test_default_run_uses_base_parser_and_chunker(run: RunSettings | None) -> None:
    tools = _run_tools()

    assert tools.parser_for(run) is tools._parser
    assert tools.chunker_for(run) is tools._chunker


def test_a_cap_above_every_profile_keeps_the_base_chunker() -> None:
    tools = _run_tools()

    assert tools.chunker_for(RunSettings("rev_1", chunk_max_tokens=4096)) is tools._chunker


def test_cap_builds_one_cached_chunker() -> None:
    tools = _run_tools()
    first = tools.chunker_for(RunSettings("rev_1", chunk_max_tokens=CAP))
    second = tools.chunker_for(RunSettings("rev_2", chunk_max_tokens=CAP))

    assert first is second
    assert first is not tools._chunker
    document = _canonical_document()
    assert ApproximateTokenCounter().count(" ".join(e.content for e in document.content)) > 2000

    result = first.chunk(
        ChunkingRequest(
            tenant_id="tenant-1",
            document_version_id="version-1",
            document=document,
            connector_type="local",
            content_type="page",
        )
    )

    counter = ApproximateTokenCounter()
    evidence = [chunk for chunk in result.chunks if chunk.record_kind == "evidence"]
    assert len(evidence) > 1
    assert all(counter.count(chunk.content) <= CAP for chunk in evidence)


def test_each_combination_of_parser_overrides_builds_one_registry() -> None:
    catalog = SimpleNamespace(build_registry=Mock(side_effect=lambda **_overrides: object()))
    tools = _run_tools(parsers=catalog)

    capped = tools.parser_for(RunSettings("rev_1", max_pdf_pages=5))
    capped_again = tools.parser_for(RunSettings("rev_2", max_pdf_pages=5))
    without_ocr = tools.parser_for(RunSettings("rev_3", max_pdf_pages=5, ocr_enabled=False))

    assert capped is capped_again
    assert capped is not without_ocr
    assert [call.kwargs for call in catalog.build_registry.call_args_list] == [
        {"max_pages": 5, "ocr_enabled": None, "ocr_languages": None},
        {"max_pages": 5, "ocr_enabled": False, "ocr_languages": None},
    ]


def test_parser_overrides_reach_the_pdf_and_image_families() -> None:
    run = RunSettings("rev_1", max_pdf_pages=5, ocr_enabled=False)

    registry = _run_tools().parser_for(run)

    assert registry.create("pdf").config.max_pages == 5
    assert registry.create("pdf").engine.options.ocr_enabled is False
    assert registry.create("image").config.enabled is False


def test_overlap_override_builds_one_cached_chunker_distinct_from_a_cap_override() -> None:
    tools = _run_tools()

    overlap_only = tools.chunker_for(RunSettings("rev_1", chunk_overlap_tokens=10))
    same_overlap = tools.chunker_for(RunSettings("rev_2", chunk_overlap_tokens=10))
    cap_only = tools.chunker_for(RunSettings("rev_3", chunk_max_tokens=CAP))

    assert overlap_only is not tools._chunker
    assert overlap_only is same_overlap
    assert overlap_only is not cap_only
    assert tools.chunker_for(RunSettings("rev_4")) is tools._chunker


def test_default_run_uses_the_boot_representation_encoder() -> None:
    tools = _run_tools()
    boot = tools._representations

    assert tools.representations_for(None) is boot
    assert tools.representations_for(RunSettings("rev_1")) is boot


def test_embedding_batch_size_builds_one_cached_encoder_per_distinct_value() -> None:
    tools = _run_tools()

    first = tools.representations_for(RunSettings("rev_1", embedding_batch_size=8))
    second = tools.representations_for(RunSettings("rev_2", embedding_batch_size=8))
    other = tools.representations_for(RunSettings("rev_3", embedding_batch_size=16))

    assert first is second
    assert first is not other
    assert first._encoder._policy.batch_size == 8
    assert other._encoder._policy.batch_size == 16


def test_representations_for_without_an_encoder_raises() -> None:
    chunking = default_chunking_settings()
    tools = RunTools(
        parser=cast(Any, object()),
        chunker=build_default_chunker(config=chunking.config),
        chunking=chunking,
        parsers=load_parser_catalog(REPO_ROOT / "config" / "ingestion" / "parsers.yaml"),
        build_chunker=lambda config: build_default_chunker(config=config, refiner=chunking.refiner),
    )

    with pytest.raises(HarborConfigurationError):
        tools.representations_for(None)


@pytest.mark.asyncio
async def test_chunk_stage_uses_run_cap() -> None:
    run = RunSettings("rev_1", chunk_max_tokens=CAP)
    chunker = Mock()
    chunker.chunk.return_value = SimpleNamespace(chunks=(), statistics="stats")
    run_tools = Mock()
    run_tools.chunker_for.return_value = chunker
    chunk_writer = SimpleNamespace(put=AsyncMock())
    dependencies = SimpleNamespace(
        chunker_for=run_tools.chunker_for,
        chunker=object(),
        failures=object(),
        control=SimpleNamespace(),
        canonical_artifacts=None,
        chunk_reader=None,
        projection_artifacts=None,
        chunk_writer=chunk_writer,
    )
    stages = DocumentMaterializationStages(cast(Any, dependencies))
    stages._lifecycle = SimpleNamespace(record_chunks=AsyncMock())  # type: ignore[assignment]
    stages._required_snapshot = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(chunk_artifact=None, chunk_index_artifact=None)
    )
    stages._canonical = AsyncMock(  # type: ignore[method-assign]
        return_value=_canonical_document(1)
    )
    request = SimpleNamespace(
        tenant_id="tenant-1",
        run_settings=run,
        source_identity=SimpleNamespace(connector_type=SimpleNamespace(value="local")),
    )
    prepared = SimpleNamespace(
        requires_processing=True, document_id="doc-1", document_version_id="version-1"
    )

    statistics = await stages.chunk_and_validate(cast(Any, request), cast(Any, prepared))

    run_tools.chunker_for.assert_called_once_with(run)
    chunker.chunk.assert_called_once()
    assert statistics == "stats"


@pytest.mark.asyncio
async def test_parse_activity_maps_parser_unavailable_to_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = ParserUnavailableError("the PDF reader is not installed")

    with pytest.raises(ApplicationError) as raised:
        await _parse_that_raises(error, monkeypatch)

    assert raised.value.type == "parser_unavailable"
    assert raised.value.non_retryable is True


@pytest.mark.asyncio
async def test_parse_activity_leaves_a_reader_that_is_down_to_the_retry_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = PageReaderDownError("The page reader did not answer: ConnectionError")

    with pytest.raises(PageReaderDownError):
        await _parse_that_raises(error, monkeypatch)

    failure = ingestion_failure_classifier().classify("ParseAndNormalize", error)
    assert (failure.category, failure.retryable, failure.code) == (
        FailureCategory.TRANSIENT,
        True,
        "page_reader_down",
    )


async def _parse_that_raises(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the parse activity on a document whose parser raises ``error``."""
    preparation = SimpleNamespace(parse_and_normalize=AsyncMock(side_effect=error))
    runtime = SimpleNamespace(
        stages=SimpleNamespace(preparation=preparation),
        source_plans=None,
    )
    activities = IngestionActivities(cast(Any, runtime))
    activities._documents = cast(
        Any, SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(request="release")))
    )
    activities._observability = cast(Any, SimpleNamespace(boundary=_passthrough_boundary))
    monkeypatch.setattr(activity_module, "last_heartbeat_detail", lambda: None)
    document = SimpleNamespace(task_id="task-1", document_index=0)
    request = SimpleNamespace(document=document, document_id="doc-1")
    monkeypatch.setattr(activity_module, "to_capture_stage", lambda value: "capture")

    await activities.parse_and_normalize(cast(Any, request))


def _passthrough_boundary(name: str) -> AbstractContextManager[None]:
    return nullcontext()


@pytest.mark.asyncio
async def test_an_unavailable_parser_is_recorded_retryable() -> None:
    from harborrag_runtime.ingestion.source.documents import SourceDocumentService
    from harborrag_runtime.temporal.failure_handling import durable_failure
    from runtime_ingestion.unit.source.test_plan import _planned

    recorded = AsyncMock()
    control = SimpleNamespace(tasks=SimpleNamespace(record_document_result=recorded))
    service = SourceDocumentService(control=cast(Any, control), documents=cast(Any, object()))
    error = ApplicationError("unavailable", type="parser_unavailable", non_retryable=True)
    error_type, _ = durable_failure(error)

    await service.record_failed_document(
        "task-1", _planned(), error_type=error_type, failed_stage="ParseAndNormalize"
    )

    result = recorded.await_args.args[0].result
    assert result["safe_error_code"] == "document_release_parser_unavailable"
    assert result["retryable"] is True


@pytest.mark.asyncio
async def test_direct_mode_records_an_unavailable_parser_like_temporal_mode() -> None:
    from harborrag_runtime.ingestion.failure_classification import ingestion_failure_classifier
    from harborrag_runtime.ingestion.source.documents import SourceDocumentService
    from runtime_ingestion.unit.source.test_plan import _planned

    error = ParserUnavailableError("the PDF reader is not installed")
    error.harborrag_stage = "ParseAndNormalize"  # type: ignore[attr-defined]
    recorded = AsyncMock()
    control = SimpleNamespace(tasks=SimpleNamespace(record_document_result=recorded))
    documents = SimpleNamespace(release=AsyncMock(side_effect=error))
    service = SourceDocumentService(control=cast(Any, control), documents=cast(Any, documents))

    await service.release_one("task-1", _planned(), cast(Any, object()))

    result = recorded.await_args.args[0].result
    failure = ingestion_failure_classifier().classify("ParseAndNormalize", error)
    assert (failure.code, failure.retryable) == ("parser_unavailable", True)
    assert result["safe_error_code"] == "document_release_parser_unavailable"
    assert result["retryable"] is True
