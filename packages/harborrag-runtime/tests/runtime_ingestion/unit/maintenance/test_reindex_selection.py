"""Pages that only their next scan can update never keep a reindex from other documents."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from harborrag_core.chunking import ConnectorType
from harborrag_core.domain.raw_document import RawDocument
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion import (
    ChangeFingerprintBuilder,
    ReindexJob,
    ReindexJobState,
    SourceIdentity,
)
from harborrag_core.ingestion.identity import identity_for_source
from harborrag_engine.ingestion.maintenance.reindex import DocumentReindexService, ReindexRequest
from harborrag_engine.ingestion.release.dependencies import DocumentReleaseDependencies
from harborrag_engine.ingestion.release.service import DocumentReleaseService

from ...fixtures.connectors import SourceConnector
from ...fixtures.release import (
    ReleaseResources,
    build_control_plane,
    build_dependencies,
    build_release_resources,
    processing_profile,
    release_request,
)

pytestmark = pytest.mark.unit

_TARGET = processing_profile().model_copy(update={"graph_projection_version": "graph-v2"})
_CURRENT_PAGE: dict[str, object] = {"content_type": "confluence_page", "page_contributors": []}
_OLD_PAGE: dict[str, object] = {"content_type": "confluence_page"}
"""Metadata of a page stored before contributors were recorded."""


class _PageConnector(SourceConnector):
    """Loads each page with the metadata its source record carries."""

    def load(self, record: SourceRecord) -> RawDocument:
        raw = super().load(record)
        return replace(raw, metadata={**raw.metadata, **record.metadata})


def _page(number: int) -> SourceIdentity:
    return SourceIdentity(
        tenant_id="default",
        connector_type=ConnectorType.CONFLUENCE,
        connection_id="wiki",
        source_item_id=f"confluence://ENG/{number}",
        source_scope_id="ENG",
    )


@dataclass
class _Corpus:
    """Published pages, listed in the document-ID order a reindex selects them in."""

    resources: ReleaseResources
    dependencies: DocumentReleaseDependencies
    document_ids: tuple[str, ...]

    async def reindex(self, *, limit: int, document_id: str | None = None) -> ReindexJob:
        return await DocumentReindexService(self.dependencies).run(
            ReindexRequest(
                reindex_job_id="reindex-1",
                tenant_id="default",
                processing=_TARGET,
                document_id=document_id,
                limit=limit,
            )
        )

    async def reindexed(self) -> list[bool]:
        """Return, for each page in order, whether its active version has the new profile."""
        target = ChangeFingerprintBuilder().processing_fingerprint(profile=_TARGET)
        versions = self.resources.control.document_versions
        snapshots = [await versions.active_snapshot(item) for item in self.document_ids]
        return [
            snapshot is not None and snapshot.fingerprints.processing_fingerprint == target
            for snapshot in snapshots
        ]


@asynccontextmanager
async def _corpus(tmp_path: Path, pages: Sequence[dict[str, object]]) -> AsyncIterator[_Corpus]:
    """Publish one page per metadata mapping, so that document IDs sort in the given order."""
    resources = build_release_resources(build_control_plane(tmp_path))
    async with resources.control, resources.store:
        dependencies = build_dependencies(resources)
        sources = sorted((_page(number) for number in range(len(pages))), key=identity_for_source)
        for source, metadata in zip(sources, pages, strict=True):
            await DocumentReleaseService(dependencies).release(
                replace(
                    release_request(source_version="1"),
                    source=SourceRecord(
                        id=source.source_item_id,
                        source_type="text/plain",
                        locator="1",
                        metadata=metadata,
                    ),
                    source_identity=source,
                ),
                _PageConnector(),
            )
        yield _Corpus(resources, dependencies, tuple(map(identity_for_source, sources)))


def _counts(job: ReindexJob) -> tuple[int, int, int, int, int]:
    return (
        job.scanned_count,
        job.processed_count,
        job.published_count,
        job.skipped_count,
        job.failure_count,
    )


@pytest.mark.asyncio
async def test_more_old_pages_than_the_limit_do_not_hide_a_stale_document(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with _corpus(tmp_path, [_OLD_PAGE, _OLD_PAGE, _OLD_PAGE, _CURRENT_PAGE]) as corpus:
        with caplog.at_level(logging.INFO, logger="harborrag.engine.ingestion.maintenance.reindex"):
            job = await corpus.reindex(limit=2)
        reindexed = await corpus.reindexed()

    assert reindexed == [False, False, False, True]
    assert job.status == ReindexJobState.COMPLETED
    assert _counts(job) == (4, 4, 1, 3, 0)
    assert job.last_error_code is None
    assert [record.levelno for record in caplog.records] == [logging.INFO] * 3
    assert "Worker guide" not in caplog.text


@pytest.mark.asyncio
async def test_the_limit_bounds_the_documents_that_are_worked_on(tmp_path: Path) -> None:
    pages = [_OLD_PAGE, _CURRENT_PAGE, _OLD_PAGE, _CURRENT_PAGE, _CURRENT_PAGE]
    async with _corpus(tmp_path, pages) as corpus:
        job = await corpus.reindex(limit=2)
        reindexed = await corpus.reindexed()

    assert reindexed == [False, True, False, True, False]
    assert _counts(job) == (4, 4, 2, 2, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "expected"),
    [(_OLD_PAGE, (1, 1, 0, 1, 0)), (_CURRENT_PAGE, (1, 1, 1, 0, 0))],
    ids=["old", "current"],
)
async def test_reindexing_one_named_document_finishes(
    tmp_path: Path, page: dict[str, object], expected: tuple[int, int, int, int, int]
) -> None:
    async with _corpus(tmp_path, [page, _CURRENT_PAGE]) as corpus:
        job = await corpus.reindex(limit=1, document_id=corpus.document_ids[0])
        reindexed = await corpus.reindexed()

    assert job.status == ReindexJobState.COMPLETED
    assert _counts(job) == expected
    assert reindexed == [page is _CURRENT_PAGE, False]


@pytest.mark.asyncio
async def test_a_document_without_a_valid_profile_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _corpus(tmp_path, [_CURRENT_PAGE, _CURRENT_PAGE]) as corpus:
        artifacts = corpus.dependencies.canonical_artifacts
        broken = await corpus.resources.control.document_versions.active_snapshot(
            corpus.document_ids[0]
        )
        assert broken is not None
        load = artifacts.get

        async def without_profile(reference, *, context):
            document = await load(reference, context=context)
            if reference == broken.canonical_artifact:
                document.provenance.extra.pop("processing_profile")
            return document

        monkeypatch.setattr(artifacts, "get", without_profile)
        job = await corpus.reindex(limit=2)
        reindexed = await corpus.reindexed()

    assert reindexed == [False, True]
    assert job.status == ReindexJobState.FAILED
    assert _counts(job) == (2, 2, 1, 0, 1)
    assert job.last_error_code == "reindex-valueerror"
