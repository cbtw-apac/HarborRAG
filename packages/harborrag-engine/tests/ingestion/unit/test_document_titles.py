"""The documents page and the failure inbox show a title beside a stable ``document_ref``."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from harborrag_core.ingestion import (
    FailurePage,
    IngestionTask,
    IngestionTaskState,
    StoredFailure,
    StoredTaskDocumentResult,
    TaskDocumentPage,
)
from harborrag_engine.control_plane.connection_views import IngestionLinks
from harborrag_engine.ingestion.failure_inbox import FailureInboxService
from harborrag_engine.ingestion.operations import IngestionOperations

pytestmark = pytest.mark.unit

_AT = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
_STORED_AND_SHOWN = [
    pytest.param(
        {"source_item_id": "sharepoint://site/drive/item", "title": "Report.pdf"},
        ("sharepoint://site/drive/item", "Report.pdf"),
        id="title-beside-the-source-id",
    ),
    pytest.param({"source_item_id": "docs/a.md"}, ("docs/a.md", None), id="no-title"),
    pytest.param(
        {"source_item_id": "docs/a.md", "title": ""}, ("docs/a.md", None), id="blank-title"
    ),
    pytest.param({"title": "Report.pdf"}, ("doc-1", "Report.pdf"), id="no-source-id"),
]


class _Connections:
    async def list(self, **_: object) -> tuple[tuple[()], None]:
        return (), None


class _Runs:
    """Run registry holding one failed document with the stored ``result``."""

    def __init__(self, result: dict[str, object]) -> None:
        self._result = result

    async def get(self, task_id: str) -> IngestionTask:
        return IngestionTask(
            task_id=task_id,
            source_scope_id="scope",
            status=IngestionTaskState.FAILED,
            request={"tenant_id": "acme"},
            submitted_at=_AT,
        )

    async def document_results_page(self, task_id: str, **_: object) -> TaskDocumentPage:
        stored = StoredTaskDocumentResult(task_id, "doc-1", None, "failed", self._result, _AT)
        return TaskDocumentPage((stored,), has_more=False)

    async def failure_page(self, **_: object) -> FailurePage:
        stored = StoredFailure("run-1", "doc-1", "demo/wiki", self._result, _AT, 1, False)
        return FailurePage((stored,), has_more=False, counts={"unknown": 1}, total=None)


def _services(result: dict[str, object]) -> tuple[IngestionOperations, FailureInboxService]:
    async def runs() -> Any:
        return _Runs(result)

    connections = cast(Any, _Connections)
    actions = cast(Any, SimpleNamespace())
    return (
        IngestionOperations(
            connections=connections,
            runs=runs,
            links=IngestionLinks(None, "default", None),
            actions=actions,
        ),
        FailureInboxService(connections=connections, runs=runs, actions=actions),
    )


@pytest.mark.parametrize(("stored", "shown"), _STORED_AND_SHOWN)
@pytest.mark.asyncio
async def test_documents_page_shows_the_title_beside_the_reference(
    stored: dict[str, object], shown: tuple[str, str | None]
) -> None:
    operations, _ = _services(stored)

    page = await operations.documents(
        tenant_id="acme", ingestion_id="run-1", status="all", cursor=None, limit=20
    )

    assert [(item["document_ref"], item["title"]) for item in page["items"]] == [shown]


@pytest.mark.parametrize(("stored", "shown"), _STORED_AND_SHOWN)
@pytest.mark.asyncio
async def test_failure_inbox_shows_the_title_beside_the_reference(
    stored: dict[str, object], shown: tuple[str, str | None]
) -> None:
    _, inbox = _services(stored)

    page = await inbox.page(
        tenant_id="acme",
        project_id=None,
        connection_ref=None,
        stage=None,
        error_category=None,
        resolved=False,
        q=None,
        cursor=None,
        limit=20,
        include_total=False,
    )

    assert [(item["document_ref"], item["title"]) for item in page["items"]] == [shown]
