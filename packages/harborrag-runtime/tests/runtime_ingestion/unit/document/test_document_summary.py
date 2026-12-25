"""The recorded document result's title is readable even without a connector-native one."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from harborrag_core.chunking import ConnectorType
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion import (
    AdmissionSnapshot,
    ProcessingProfile,
    SourceAdmissionDecision,
    SourceIdentity,
)
from harborrag_engine.ingestion.release.models import DocumentReleaseOutcome, DocumentReleaseRequest
from harborrag_engine.ingestion.source.models import PlannedDocumentRelease
from harborrag_runtime.ingestion.source.documents import SourceDocumentService

pytestmark = pytest.mark.unit


def _planned_with_metadata(metadata: dict[str, Any]) -> PlannedDocumentRelease:
    return PlannedDocumentRelease(
        document_id="document-1",
        request=DocumentReleaseRequest(
            tenant_id="tenant-1",
            connector_name="sharepoint",
            source=SourceRecord(
                id="sharepoint://site/drive/item-id",
                source_type="application/pdf",
                locator="item-id",
                metadata=metadata,
            ),
            source_identity=SourceIdentity(
                tenant_id="tenant-1",
                connector_type=ConnectorType.SHAREPOINT,
                connection_id="sharepoint",
                source_item_id="sharepoint://site/drive/item-id",
                source_scope_id="docs",
            ),
            admission=AdmissionSnapshot(source_version="1"),
            processing=ProcessingProfile(
                parser_profile="parser-v1",
                normalizer_version="canonical-v1",
                chunk_strategy="chunks-v1",
                dense_encoder_profile="dense-v1",
                sparse_encoder_profile="sparse-v1",
                graph_projection_version="graph-v1",
            ),
        ),
    )


@pytest.mark.asyncio
async def test_published_result_title_falls_back_to_the_source_record_name() -> None:
    """SharePoint's ``SourceRecord`` carries only ``name``/``path``, no ``title``/``filename``."""
    recorded = AsyncMock()
    control = SimpleNamespace(tasks=SimpleNamespace(record_document_result=recorded))
    service = SourceDocumentService(control=cast(Any, control), documents=cast(Any, object()))

    await service.record_published_document(
        "task-1",
        _planned_with_metadata({"name": "Report.pdf", "path": "/Shared Documents/Report.pdf"}),
        DocumentReleaseOutcome(
            document_id="document-1",
            document_version_id="version-1",
            decision=SourceAdmissionDecision.NEW,
        ),
    )

    result = recorded.await_args.args[0]
    assert result.result["title"] == "Report.pdf"


@pytest.mark.asyncio
async def test_published_result_title_falls_back_to_the_file_name_in_the_path() -> None:
    """GitHub's ``SourceRecord`` names its file only in ``path``."""
    recorded = AsyncMock()
    control = SimpleNamespace(tasks=SimpleNamespace(record_document_result=recorded))
    service = SourceDocumentService(control=cast(Any, control), documents=cast(Any, object()))

    await service.record_published_document(
        "task-1",
        _planned_with_metadata({"path": "docs/guide.pdf"}),
        DocumentReleaseOutcome(
            document_id="document-1",
            document_version_id="version-1",
            decision=SourceAdmissionDecision.NEW,
        ),
    )

    result = recorded.await_args.args[0]
    assert result.result["title"] == "guide.pdf"


@pytest.mark.asyncio
async def test_published_result_title_is_none_without_a_title_or_file_name() -> None:
    recorded = AsyncMock()
    control = SimpleNamespace(tasks=SimpleNamespace(record_document_result=recorded))
    service = SourceDocumentService(control=cast(Any, control), documents=cast(Any, object()))

    await service.record_published_document(
        "task-1",
        _planned_with_metadata({}),
        DocumentReleaseOutcome(
            document_id="document-1",
            document_version_id="version-1",
            decision=SourceAdmissionDecision.NEW,
        ),
    )

    result = recorded.await_args.args[0]
    assert result.result["title"] is None


@pytest.mark.parametrize("unusable", ["   ", "", False])
@pytest.mark.asyncio
async def test_published_result_title_skips_an_unusable_candidate_for_the_next_one(
    unusable: object,
) -> None:
    """A blank or false ``title`` (e.g. an empty Graph field) must not block the fallback."""
    recorded = AsyncMock()
    control = SimpleNamespace(tasks=SimpleNamespace(record_document_result=recorded))
    service = SourceDocumentService(control=cast(Any, control), documents=cast(Any, object()))

    await service.record_published_document(
        "task-1",
        _planned_with_metadata({"title": unusable, "name": "Report.pdf"}),
        DocumentReleaseOutcome(
            document_id="document-1",
            document_version_id="version-1",
            decision=SourceAdmissionDecision.NEW,
        ),
    )

    result = recorded.await_args.args[0]
    assert result.result["title"] == "Report.pdf"
