"""The publication gate: no version goes ACTIVE unless run, document and points are labelled."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from sqlalchemy import select, update

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    DOCUMENT_FAILURES,
    DOCUMENTS,
)
from harborrag_core.contracts.errors import LabelGap, SourceLabelsInvalidError
from harborrag_core.indexing import VectorIndexRecord
from harborrag_core.ingestion import DocumentVersionState
from harborrag_core.ingestion.labels import LABEL_SOURCE_KEY, SourceLabels
from harborrag_core.ingestion.stages import DOCUMENT_STAGE_ORDER
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion.release.models import DocumentReleaseRequest
from harborrag_engine.ingestion.release.pipeline import DocumentStagePipeline
from harborrag_engine.ingestion.release.stage_models import PreparedDocumentStage

from ...fixtures.connectors import SourceConnector
from ...fixtures.release import (
    ReleaseResources,
    build_control_plane,
    build_dependencies,
    build_release_resources,
    build_release_service,
    clear_document_labels,
    release_request,
)
from ...fixtures.storage import InMemoryVectorRepository

pytestmark = [pytest.mark.graybox, pytest.mark.acl]

OTHER_LABELS = SourceLabels("default", "prj_other", "src_other")
"""Labels of another project and source of the ``default`` tenant."""


class SourceLabelDroppingRepository(InMemoryVectorRepository):
    """Vector index double that loses the source label of the first point of each upsert."""

    async def upsert_records(
        self,
        collection: str,
        points: Sequence[VectorIndexRecord],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Store the points, the first one without its ``harbor_source_id``."""
        stored = list(points)
        if stored:
            payload = {
                key: value for key, value in stored[0].payload.items() if key != LABEL_SOURCE_KEY
            }
            stored[0] = stored[0].model_copy(update={"payload": payload})
        await super().upsert_records(collection, stored, context=context)


async def _failures(control: IngestionControlPlaneDatabase) -> list[dict[str, object]]:
    """Return every recorded document failure, as stored."""
    async with control._client.sessions() as session:
        result = await session.execute(select(DOCUMENT_FAILURES))
        return [dict(row) for row in result.mappings().all()]


async def _relabel_documents(control: IngestionControlPlaneDatabase, labels: SourceLabels) -> None:
    """Give every ``documents`` row the project and source of ``labels``."""
    async with control._client.sessions.begin() as session:
        await session.execute(
            update(DOCUMENTS).values(project_id=labels.project_id, source_id=labels.source_id)
        )


async def _verified_version(
    resources: ReleaseResources,
    request: DocumentReleaseRequest,
) -> tuple[DocumentStagePipeline, PreparedDocumentStage]:
    """Run every stage before publication, leaving the candidate VERIFIED and unpublished."""
    pipeline = DocumentStagePipeline(build_dependencies(resources))
    capture = await pipeline.preparation.fetch_and_capture(request, SourceConnector())
    prepared = await pipeline.preparation.parse_and_normalize(request, capture)
    stages = pipeline.stage_functions()
    for name in DOCUMENT_STAGE_ORDER:
        await stages[name](request, prepared)
    return pipeline, prepared


@pytest.mark.asyncio
async def test_chunk_written_without_source_blocks_active_and_flags_the_document(
    tmp_path: Path,
) -> None:
    """A point stored without its source label keeps the version out of ACTIVE.

    The version is marked FAILED with the label code, and its staged points are queued
    for cleanup.

    Mutant killed: the gate removed from ``publish_version``, so the version goes ACTIVE.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    resources.vectors = SourceLabelDroppingRepository()
    async with control, resources.store:
        with pytest.raises(SourceLabelsInvalidError) as raised:
            await build_release_service(resources).release(
                release_request(source_version="1"), SourceConnector()
            )
        (failure,) = await _failures(control)
        document_id = str(failure["document_id"])
        document_version_id = str(failure["document_version_id"])
        version = await control.document_versions.get_version(document_version_id)
        active = await control.document_versions.active_snapshot(document_id)
        cleanup = await control.reliability.cleanup_for_version(document_version_id)

    assert raised.value.gap is LabelGap.CHUNK_UNLABELLED
    assert getattr(raised.value, "harborrag_stage", None) == "PublishVersion"
    assert version is not None
    assert version.state == DocumentVersionState.FAILED
    assert active is None
    assert failure["safe_error_code"] == "source_labels_invalid"
    assert failure["failed_stage"] == "PublishVersion"
    assert cleanup is not None


@pytest.mark.asyncio
async def test_document_row_with_other_labels_blocks_publication(tmp_path: Path) -> None:
    """A document row relabelled after its points were staged is not published.

    The points still carry the run's labels, so only the row comparison can refuse it.

    Mutant killed: step 2 skipped, so the version goes ACTIVE under the row's other labels.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    request = release_request(source_version="1")
    async with control, resources.store:
        pipeline, prepared = await _verified_version(resources, request)
        await _relabel_documents(control, OTHER_LABELS)

        with pytest.raises(SourceLabelsInvalidError) as raised:
            await pipeline.projections.publish_version(request, prepared)
        active = await control.document_versions.active_snapshot(prepared.document_id)

    assert raised.value.gap is LabelGap.DOCUMENT_MISMATCH
    assert active is None


@pytest.mark.asyncio
async def test_unlabelled_request_blocks_the_no_processing_branch_too(tmp_path: Path) -> None:
    """A candidate with no canonical reference to process is still refused without labels.

    The candidate is a VERIFIED version handed over without its canonical reference,
    so the pipeline goes straight to publication.

    Mutant killed: the gate placed after the ``requires_processing`` return, so this
    branch publishes an unlabelled run.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        pipeline, verified = await _verified_version(resources, release_request(source_version="1"))
        bare = PreparedDocumentStage(
            document_id=verified.document_id,
            document_version_id=verified.document_version_id,
            decision=verified.decision,
        )

        with pytest.raises(SourceLabelsInvalidError) as raised:
            await pipeline.release_prepared(release_request(source_version="1", labels=None), bare)
        active = await control.document_versions.active_snapshot(bare.document_id)

    assert bare.requires_processing is False
    assert raised.value.gap is LabelGap.RUN_UNLABELLED
    assert active is None


@pytest.mark.asyncio
async def test_retried_publish_of_the_active_version_skips_the_gate(tmp_path: Path) -> None:
    """A retried publish of the version already active is a replay, even with labels gone.

    The first publish committed and the attempt timed out. The document row's labels
    are then cleared, so the gate would refuse the retry if it ran.

    Mutant killed: the gate run on the idempotent replay, which raises
    ``DOCUMENT_UNLABELLED`` for a version that is already ACTIVE.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        first = await build_release_service(resources).release(
            release_request(source_version="1"), SourceConnector()
        )
        assert first.document_version_id is not None
        snapshot = await control.document_versions.get_version(first.document_version_id)
        assert snapshot is not None
        await clear_document_labels(control)

        retried = await DocumentStagePipeline(
            build_dependencies(resources)
        ).projections.publish_version(
            release_request(source_version="1"),
            PreparedDocumentStage(
                document_id=first.document_id,
                document_version_id=first.document_version_id,
                decision=first.decision,
                canonical_reference=snapshot.canonical_artifact,
            ),
        )
        active = await control.document_versions.active_snapshot(first.document_id)

    assert retried.publication is not None
    assert retried.publication.replayed is True
    assert active is not None
    assert str(active.document_version_id) == first.document_version_id


@pytest.mark.asyncio
async def test_labelled_release_publishes(tmp_path: Path) -> None:
    """A release whose run, document row and points all carry the run's labels goes ACTIVE.

    Mutant killed: step 3 refusing a version with no unlabelled point (``>= 0``), so no
    labelled release is ever published.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        outcome = await build_release_service(resources).release(
            release_request(source_version="1"), SourceConnector()
        )
        active = await control.document_versions.active_snapshot(outcome.document_id)
        failures = await _failures(control)

    assert outcome.published is True
    assert active is not None
    assert str(active.document_version_id) == outcome.document_version_id
    assert failures == []
