"""Relation repair writes with the labels stored on the declaring document."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import update

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import DOCUMENTS
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_runtime.ingestion import SourceIngestionService
from harborrag_runtime.ingestion.maintenance.relation_repair import GraphRelationRepairService

from ...fixtures.connectors import LinkedDocumentsConnector
from ...fixtures.release import (
    ReleaseResources,
    build_control_plane,
    build_dependencies,
    build_relation_repair_service,
    build_release_resources,
    clear_document_labels,
    processing_profile,
    source_request,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

STORED_LABELS = SourceLabels("default", "prj_stored", "src_stored")
"""Labels written on the documents after ingestion, unlike the run's own labels."""


async def _ingest_linked_documents(resources: ReleaseResources) -> GraphRelationRepairService:
    """Ingest two linked documents and return the relation repair service that linked them."""
    dependencies = build_dependencies(resources)
    repair = build_relation_repair_service(resources, dependencies)
    outcome = await SourceIngestionService(
        control=resources.control,
        documents=DocumentReleaseService(dependencies),
        relations=repair,
    ).ingest(source_request("task-repair-labels"), LinkedDocumentsConnector())
    assert outcome.published == 2
    return repair


async def _store_labels(control: IngestionControlPlaneDatabase, labels: SourceLabels) -> None:
    """Write ``labels`` on every ``documents`` row of the tenant."""
    async with control._client.sessions.begin() as session:
        await session.execute(
            update(DOCUMENTS)
            .where(DOCUMENTS.c.tenant_id == labels.tenant_id)
            .values(project_id=labels.project_id, source_id=labels.source_id)
        )


async def _repair_all(repair: GraphRelationRepairService) -> None:
    """Repair the links of every active document of the tenant."""
    await repair.repair_reindexed(
        tenant_id="default", processing=processing_profile(), anchor_document_id=None
    )


@pytest.mark.asyncio
async def test_relation_repair_writes_with_the_document_labels(tmp_path: Path) -> None:
    """Repair stamps the labels the declaring document's row holds.

    Mutant killed: repair writing with labels taken from anywhere but the document's
    row, such as the run that published it.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        repair = await _ingest_linked_documents(resources)
        await _store_labels(control, STORED_LABELS)
        writes = len(resources.graph.write_labels)

        await _repair_all(repair)

    repaired = resources.graph.write_labels[writes:]
    assert repaired
    assert {labels.labels for labels in repaired} == {STORED_LABELS}


@pytest.mark.asyncio
async def test_relation_repair_skips_an_unlabelled_document(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A declaring document without stored labels is logged and skipped before any graph write.

    Its labels are cleared after ingestion, as on a row written before labels existed.

    Mutants killed: the label lookup moved after ``replace_source_relations``, so links are
    written unlabelled, and the missing labels raised, so one such document fails
    finalization on every run of its connection.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        repair = await _ingest_linked_documents(resources)
        await clear_document_labels(control)
        writes = len(resources.graph.write_batches)
        retractions = len(resources.graph.retracted_relations)

        result = await repair.repair_reindexed(
            tenant_id="default", processing=processing_profile(), anchor_document_id=None
        )

    assert result.repaired_documents == 0
    skipped = [line for line in caplog.messages if "relation_repair_skipped" in line]
    assert skipped
    assert all("document_unlabelled" in line for line in skipped)
    assert len(resources.graph.write_batches) == writes
    assert len(resources.graph.retracted_relations) == retractions
