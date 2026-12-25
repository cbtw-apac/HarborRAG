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
    DocumentIngestionOutcome,
    ProcessingProfile,
    PublicationResult,
    SourceAdmissionDecision,
    SourceIdentity,
)
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId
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


@pytest.mark.parametrize(
    ("metadata", "title"),
    [
        pytest.param(
            {"title": "Quarterly report", "filename": "Quarterly.docx", "name": "Other.pdf"},
            "Quarterly report",
            id="title-first",
        ),
        pytest.param(
            {"filename": "Quarterly.docx", "name": "Other.pdf"},
            "Quarterly.docx",
            id="filename-before-name",
        ),
        pytest.param(
            {"title": " ", "filename": "Report.docx", "name": "Other.pdf"},
            "Report.docx",
            id="blank-title-skipped",
        ),
        pytest.param({"title": "", "name": "Report.pdf"}, "Report.pdf", id="empty-title-skipped"),
        pytest.param(
            {"title": False, "name": "Report.pdf"}, "Report.pdf", id="false-title-skipped"
        ),
        pytest.param(
            {"name": "Report.pdf", "path": "/Shared Documents/Report.pdf"},
            "Report.pdf",
            id="sharepoint-file",
        ),
        pytest.param({"path": "docs/guide.pdf"}, "guide.pdf", id="github-file"),
        pytest.param({}, None, id="nothing-readable"),
    ],
)
@pytest.mark.asyncio
async def test_published_result_records_the_first_readable_title(
    metadata: dict[str, Any], title: str | None
) -> None:
    recorded = AsyncMock()
    control = SimpleNamespace(tasks=SimpleNamespace(record_document_result=recorded))
    service = SourceDocumentService(control=cast(Any, control), documents=cast(Any, object()))

    await service.record_published_document(
        "task-1",
        _planned_with_metadata(metadata),
        DocumentReleaseOutcome(
            document_id="document-1",
            document_version_id="version-1",
            decision=SourceAdmissionDecision.NEW,
            publication=PublicationResult(
                document_id=DocumentId("document-1"),
                active_document_version_id=DocumentVersionId("version-1"),
            ),
        ),
    )

    result = recorded.await_args.args[0]
    assert result.status == DocumentIngestionOutcome.PUBLISHED.value
    assert result.result["title"] == title
