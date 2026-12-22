"""Source labels on staged evidence points, the label indexes and the tenant index."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import LabelGap, SourceLabelsInvalidError
from harborrag_core.indexing import VectorIndexRecord
from harborrag_core.ingestion import VectorProjectionBatch
from harborrag_core.ingestion.labels import LABEL_PAYLOAD_KEYS, LABEL_TENANT_KEY, SourceLabels
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_engine.ingestion import (
    EVIDENCE_INDEX,
    VectorProjectionPolicy,
    VectorProjectionStore,
)
from harborrag_engine.ingestion.projections.vector.vector_store import (
    EVIDENCE_PAYLOAD_INDEXES,
    SOURCE_LABEL_INDEXES,
)
from harborrag_engine.retrieval.evidence_filters import (
    EVIDENCE_FILTER_KEYS,
    evidence_filters_schema,
)

from .test_vector_projection_store import InMemoryVectorRepository, point

pytestmark = [pytest.mark.unit, pytest.mark.acl]

LABELS = SourceLabels(tenant_id="tenant-1", project_id="project-1", source_id="source-1")
OTHER_LABELS = SourceLabels(tenant_id="tenant-1", project_id="project-2", source_id="source-2")


def _store(repository: InMemoryVectorRepository) -> VectorProjectionStore:
    return VectorProjectionStore(
        repository,  # type: ignore[arg-type]
        VectorProjectionPolicy(dimension=3),
    )


def _batch(*point_ids: str) -> VectorProjectionBatch:
    return VectorProjectionBatch.assemble(
        evidence_records=tuple(point(point_id) for point_id in point_ids)
    )


def _context() -> StorageOperationContext:
    return StorageOperationContext.system(tenant_id="tenant-1")


@pytest.mark.asyncio
async def test_stage_stamps_labels_on_every_point() -> None:
    """Kills the mutant that merges labels into no point, or only into the first."""
    repository = InMemoryVectorRepository()

    await _store(repository).stage(_batch("a", "b", "c"), labels=LABELS, context=_context())

    stored = repository.points[EVIDENCE_INDEX].values()
    assert len(stored) == 3
    for record in stored:
        assert {key: record.payload[key] for key in LABEL_PAYLOAD_KEYS} == LABELS.payload()
        assert record.payload["document_id"] == "document-1"
        assert record.payload["document_version_id"] == "version-1"


@pytest.mark.asyncio
async def test_labels_change_no_point_id_or_vector() -> None:
    """Kills the mutant that hashes the labels into the point ID."""
    first, second = InMemoryVectorRepository(), InMemoryVectorRepository()

    await _store(first).stage(_batch("a", "b"), labels=LABELS, context=_context())
    await _store(second).stage(_batch("a", "b"), labels=OTHER_LABELS, context=_context())

    for repository in (first, second):
        stored = repository.points[EVIDENCE_INDEX]
        assert set(stored) == {"a", "b"}
        assert all(record.vector == [0.1, 0.2, 0.3] for record in stored.values())


@pytest.mark.asyncio
async def test_stage_refuses_labels_of_another_tenant() -> None:
    """Kills the mutant that removes the tenant check before the write."""
    repository = InMemoryVectorRepository()
    foreign = SourceLabels(tenant_id="tenant-2", project_id="project-1", source_id="source-1")

    with pytest.raises(SourceLabelsInvalidError) as raised:
        await _store(repository).stage(_batch("a"), labels=foreign, context=_context())

    assert raised.value.gap is LabelGap.DOCUMENT_MISMATCH
    assert repository.upsert_calls == 0
    assert repository.points == {}


def test_policy_indexes_label_keys_and_names_the_tenant_index() -> None:
    """Kills the mutant that leaves the label keys unindexed or the tenant index unnamed."""
    spec = VectorProjectionPolicy(dimension=3).index(EVIDENCE_INDEX, tenant_id="tenant-1")

    assert set(LABEL_PAYLOAD_KEYS) <= set(spec.metadata_indexes)
    assert spec.tenant_index == "harbor_tenant_id" == LABEL_TENANT_KEY
    assert SOURCE_LABEL_INDEXES == LABEL_PAYLOAD_KEYS


def test_label_keys_are_not_public_filter_keys() -> None:
    """Kills the mutant that adds the label keys to EVIDENCE_PAYLOAD_INDEXES (user-filterable)."""
    schema_keys = evidence_filters_schema()["propertyNames"]["anyOf"][0]["enum"]  # type: ignore[index]

    assert set(LABEL_PAYLOAD_KEYS).isdisjoint(EVIDENCE_FILTER_KEYS)
    assert set(LABEL_PAYLOAD_KEYS).isdisjoint(EVIDENCE_PAYLOAD_INDEXES)
    assert set(LABEL_PAYLOAD_KEYS).isdisjoint(schema_keys)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value"),
    [
        (LABEL_TENANT_KEY, "tenant-9"),
        ("harbor_project_id", "project-9"),
        ("harbor_source_id", "source-9"),
        (None, None),
    ],
    ids=["wrong-tenant", "wrong-project", "wrong-source", "no-labels"],
)
async def test_has_unlabelled_points_finds_a_missing_or_differing_label(
    key: str | None, value: str | None
) -> None:
    """Kills the mutant that finds only missing keys, or checks only the tenant key."""
    repository = InMemoryVectorRepository()
    store = _store(repository)
    await store.stage(_batch("ok", "bad"), labels=LABELS, context=_context())
    stored = repository.points[EVIDENCE_INDEX]
    stored["bad"] = (
        _without_labels(stored["bad"])
        if key is None or value is None
        else _with(stored["bad"], key, value)
    )

    assert await store.has_unlabelled_points("version-1", LABELS, context=_context())
    assert not await store.has_unlabelled_points("version-2", LABELS, context=_context())


@pytest.mark.asyncio
async def test_has_unlabelled_points_is_false_for_a_fully_labelled_version() -> None:
    """A version staged with its labels has no unlabelled point."""
    repository = InMemoryVectorRepository()
    store = _store(repository)
    await store.stage(_batch("a", "b"), labels=LABELS, context=_context())

    assert not await store.has_unlabelled_points("version-1", LABELS, context=_context())


def _without_labels(record: VectorIndexRecord) -> VectorIndexRecord:
    payload = {key: value for key, value in record.payload.items() if key not in LABEL_PAYLOAD_KEYS}
    return record.model_copy(update={"payload": payload})


def _with(record: VectorIndexRecord, key: str, value: str) -> VectorIndexRecord:
    return record.model_copy(update={"payload": {**record.payload, key: value}})
