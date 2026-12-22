"""The label backfill fakes' own test controls.

The port behaviour they share with the PostgreSQL, Qdrant and FalkorDB adapters is pinned by
the contract suites in each adapter package.
"""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.indexing import FilterOperator, VectorFilter, VectorFilterCondition
from harborrag_core.ingestion.labels import LABEL_TENANT_KEY, SourceLabels
from harborrag_core.ingestion.states import GraphOwnershipScope
from harborrag_core.ports.labels import (
    DocumentLabelReaderPort,
    GraphLabelPort,
    GraphLabelSelection,
    LabelPage,
    VectorPayloadMaintenancePort,
)
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.testing.label_fakes import (
    InMemoryDocumentLabels,
    InMemoryGraphLabels,
    InMemoryVectorPayloads,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "tenant-a"
OTHER_TENANT = "tenant-b"
INDEX = "chunks"
LABELS = SourceLabels(tenant_id=TENANT, project_id="project-1", source_id="source-1")
CONTEXT = StorageOperationContext.system(TENANT, operation_kind="label_backfill")


def _condition(field: str, operator: FilterOperator, value: object) -> VectorFilterCondition:
    return VectorFilterCondition(field=field, operator=operator, value=value)


def test_fakes_satisfy_their_ports() -> None:
    """Kills the mutant that drops a port method from a fake: its isinstance check fails."""
    assert isinstance(InMemoryDocumentLabels(), DocumentLabelReaderPort)
    assert isinstance(InMemoryVectorPayloads(), VectorPayloadMaintenancePort)
    assert isinstance(InMemoryGraphLabels(), GraphLabelPort)


@pytest.mark.asyncio
async def test_vector_fake_fail_after_stops_the_nth_set_payload() -> None:
    """Kills the mutant where fail_after never raises: a run could not be stopped partway."""
    store = InMemoryVectorPayloads()
    store.add_point(TENANT, INDEX, "p1", vector=(0.1, 0.2), payload={"document_id": "d1"})
    store.add_point(TENANT, INDEX, "p2", vector=(0.3, 0.4), payload={"document_id": "d2"})
    store.fail_after(1)
    only_d1 = VectorFilter(must=[_condition("document_id", FilterOperator.EQUALS, "d1")])
    only_d2 = VectorFilter(must=[_condition("document_id", FilterOperator.EQUALS, "d2")])

    await store.set_payload(INDEX, only_d1, LABELS.payload(), context=CONTEXT)
    with pytest.raises(HarborUnavailableError):
        await store.set_payload(INDEX, only_d2, LABELS.payload(), context=CONTEXT)

    assert store.payload(TENANT, INDEX, "p1")[LABEL_TENANT_KEY] == TENANT
    assert LABEL_TENANT_KEY not in store.payload(TENANT, INDEX, "p2")
    assert store.vector(TENANT, INDEX, "p1") == (0.1, 0.2)


@pytest.mark.asyncio
async def test_vector_fake_merges_payload_and_keeps_existing_keys() -> None:
    """Kills the mutant where set_payload overwrites the payload instead of merging."""
    store = InMemoryVectorPayloads()
    store.add_point(TENANT, INDEX, "p1", vector=(1.0,), payload={"document_id": "d1"})

    await store.set_payload(INDEX, VectorFilter(), LABELS.payload(), context=CONTEXT)

    assert store.payload(TENANT, INDEX, "p1") == {"document_id": "d1", **LABELS.payload()}


@pytest.mark.asyncio
async def test_vector_fake_evaluates_must_should_and_must_not_like_qdrant() -> None:
    """Kills the mutants that treat NOT_IN as IN, ignore should, or ignore must_not."""
    store = InMemoryVectorPayloads()
    store.add_point(TENANT, INDEX, "p1", vector=(1.0,), payload={"document_id": "d1", "kind": "a"})
    store.add_point(TENANT, INDEX, "p2", vector=(1.0,), payload={"document_id": "d2", "kind": "b"})
    store.add_point(TENANT, INDEX, "p3", vector=(1.0,), payload={"kind": "a"})
    kind_a = _condition("kind", FilterOperator.EQUALS, "a")
    in_d1_d2 = _condition("document_id", FilterOperator.IN, ["d1", "d2"])
    not_d1 = _condition("document_id", FilterOperator.NOT_EQUALS, "d1")
    not_in_d1 = _condition("document_id", FilterOperator.NOT_IN, ["d1"])

    async def count(filters: VectorFilter) -> int:
        return await store.count_records(INDEX, filters, context=CONTEXT)

    assert await count(VectorFilter()) == 3
    assert await count(VectorFilter(must=[kind_a, in_d1_d2])) == 1
    assert await count(VectorFilter(should=[kind_a, in_d1_d2])) == 3
    assert await count(VectorFilter(must_not=[kind_a])) == 1
    assert await count(VectorFilter(must=[not_d1])) == 2
    assert await count(VectorFilter(must=[not_in_d1])) == 2
    assert await count(VectorFilter(must_not=[not_d1])) == 1


@pytest.mark.asyncio
async def test_vector_fake_fail_flag_raises_instead_of_counting_zero() -> None:
    """Kills the mutant where a store failure is returned as a count of zero."""
    store = InMemoryVectorPayloads()
    store.fail = True

    with pytest.raises(HarborUnavailableError):
        await store.count_records(INDEX, VectorFilter(), context=CONTEXT)


@pytest.mark.asyncio
async def test_graph_fake_stamps_only_selected_rule_gl_records_once() -> None:
    """Kills the mutants that stamp placeholders or TENANT records, or stamp twice.

    The placeholder and the TENANT record still lack the tenant label, which only their own
    count reports. The audit counts the record of the document outside the selection.
    """
    graph = InMemoryGraphLabels()
    own = GraphOwnershipScope.DOCUMENT_VERSION
    graph.add_knowledge_record(
        TENANT, "n1", ownership_scope=own, document_id="d1", document_version_id="v-d1"
    )
    graph.add_knowledge_record(
        TENANT,
        "n2",
        ownership_scope=own,
        document_id="d1",
        document_version_id="v-d1",
        placeholder=True,
    )
    graph.add_knowledge_record(
        TENANT,
        "n3",
        ownership_scope=GraphOwnershipScope.TENANT,
        document_id="d1",
        document_version_id="v-d1",
    )
    graph.add_knowledge_record(
        TENANT, "n4", ownership_scope=GraphOwnershipScope.SOURCE_SCOPE, source_scope_id="scope-1"
    )
    graph.add_knowledge_record(
        TENANT, "n5", ownership_scope=own, document_id="d9", document_version_id="v-d9"
    )
    graph.add_topology_record(TENANT, "t1", build_id="b1")
    selection = GraphLabelSelection(
        version_ids=("v-d1",), build_ids=("b1",), source_scope_ids=("scope-1",)
    )

    assert await graph.count_mislabelled(LABELS, selection, context=CONTEXT) == 3
    assert await graph.stamp(LABELS, selection, context=CONTEXT) == 3
    assert await graph.stamp(LABELS, selection, context=CONTEXT) == 0
    assert graph.properties(TENANT, "n2") == {}
    assert graph.properties(TENANT, "n3") == {}
    assert graph.properties(TENANT, "n5") == {}
    assert graph.properties(TENANT, "t1") == LABELS.payload()
    assert await graph.count_tenant_records_mislabelled(context=CONTEXT) == 2
    assert await graph.count_unlabelled(known_source_ids={"source-1"}, context=CONTEXT) == 1


@pytest.mark.asyncio
async def test_graph_fake_selects_a_version_s_record_that_names_no_document() -> None:
    """A selected version selects its record with or without a document ID, as in FalkorDB.

    Kills the mutant that looks only at the source scope of a record without a document.
    """
    graph = InMemoryGraphLabels()
    graph.add_knowledge_record(
        TENANT,
        "n1",
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        document_version_id="v-d1",
        source_scope_id="scope-1",
    )
    version = GraphLabelSelection(version_ids=("v-d1",))
    known = {"source-1"}

    selected = await graph.count_mislabelled(LABELS, version, context=CONTEXT)
    rest = await graph.count_unlabelled(known_source_ids=known, reported=version, context=CONTEXT)

    assert (selected, rest) == (1, 0)


@pytest.mark.asyncio
async def test_document_fake_fill_missing_labels_only_mapped_documents() -> None:
    """Kills the mutants that label an unmapped connection or ignore the limit."""
    store = InMemoryDocumentLabels()
    store.add_source("conn-1", LABELS)
    for name, connection in (("d1", "conn-1"), ("d2", "conn-1"), ("d3", "conn-gone")):
        store.add_document(TENANT, name, connection_id=connection)

    assert await store.fill_missing(TENANT, limit=1) == 1
    assert await store.fill_missing(TENANT, limit=10) == 1
    assert await store.fill_missing(TENANT, limit=10) == 0
    assert store.labels_of(TENANT, "d3") is None
    summary = await store.summary(TENANT)
    assert summary.sources[0].documents == 2
    assert [item.connection_id for item in summary.unmapped] == ["conn-gone"]


@pytest.mark.asyncio
async def test_document_fake_page_reads_after_cursor_with_expected_points() -> None:
    """Kills the mutants that ignore the cursor or count points of inactive versions."""
    store = InMemoryDocumentLabels()
    for name in ("d1", "d2", "d3"):
        store.add_document(TENANT, name, connection_id="c", labels=LABELS)
    store.add_version(TENANT, "v1", document_id="d2", active=True, evidence_point_ids=["p1", "p2"])
    store.add_version(TENANT, "v2", document_id="d2", evidence_point_ids=["p3"])
    store.add_build(TENANT, "b1", document_id="d2")

    page = await store.page(TENANT, "source-1", after="d1", limit=1)

    assert page.document_ids == ("d2",)
    assert page.version_ids == ("v1", "v2")
    assert page.active_version_ids == ("v1",)
    assert page.build_ids == ("b1",)
    assert page.expected_points == 2
    assert page.next_after == "d2"


@pytest.mark.asyncio
async def test_vector_fake_ignores_other_tenants_collections() -> None:
    """Kills the mutant where the fake ignores the context tenant and counts or stamps all."""
    store = InMemoryVectorPayloads()
    store.add_point(TENANT, INDEX, "p1", vector=(1.0,), payload={"document_id": "d1"})
    store.add_point(OTHER_TENANT, INDEX, "p1", vector=(1.0,), payload={"document_id": "d1"})

    assert await store.count_records(INDEX, VectorFilter(), context=CONTEXT) == 1
    await store.set_payload(INDEX, VectorFilter(), LABELS.payload(), context=CONTEXT)

    assert store.payload(TENANT, INDEX, "p1")[LABEL_TENANT_KEY] == TENANT
    assert LABEL_TENANT_KEY not in store.payload(OTHER_TENANT, INDEX, "p1")


@pytest.mark.asyncio
async def test_graph_fake_ignores_other_tenants_graphs() -> None:
    """Kills the mutant where the fake ignores the context tenant and counts or stamps all."""
    graph = InMemoryGraphLabels()
    own = GraphOwnershipScope.DOCUMENT_VERSION
    graph.add_knowledge_record(
        TENANT, "n1", ownership_scope=own, document_id="d1", document_version_id="v-d1"
    )
    graph.add_knowledge_record(
        OTHER_TENANT, "n1", ownership_scope=own, document_id="d1", document_version_id="v-d1"
    )
    selection = GraphLabelSelection(version_ids=("v-d1",))

    assert await graph.count_mislabelled(LABELS, selection, context=CONTEXT) == 1
    assert await graph.stamp(LABELS, selection, context=CONTEXT) == 1
    assert await graph.count_unlabelled(known_source_ids={"source-1"}, context=CONTEXT) == 0

    assert graph.properties(OTHER_TENANT, "n1") == {}
    other = StorageOperationContext.system(OTHER_TENANT, operation_kind="label_backfill")
    assert await graph.count_unlabelled(known_source_ids={"source-1"}, context=other) == 1


@pytest.mark.asyncio
async def test_document_fake_reads_and_fills_only_the_named_tenant() -> None:
    """Kills the mutant where the document fake ignores the tenant argument."""
    store = InMemoryDocumentLabels()
    store.add_source("conn-1", LABELS)
    store.add_document(TENANT, "d1", connection_id="conn-1")
    store.add_document(OTHER_TENANT, "d2", connection_id="conn-1")

    assert await store.fill_missing(TENANT, limit=10) == 1
    assert store.labels_of(OTHER_TENANT, "d2") is None
    assert (await store.summary(OTHER_TENANT)).sources == ()


def test_label_page_next_after_is_last_document_or_none() -> None:
    """Kills the mutant where next_after returns the first document or '' for an empty page."""
    page = LabelPage(
        document_ids=("d1", "d2"),
        version_ids=(),
        active_version_ids=(),
        build_ids=(),
        expected_points=0,
    )
    empty = LabelPage(
        document_ids=(),
        version_ids=(),
        active_version_ids=(),
        build_ids=(),
        expected_points=0,
    )

    assert page.next_after == "d2"
    assert empty.next_after is None


@pytest.mark.asyncio
async def test_document_fake_keeps_the_same_document_id_apart_per_tenant() -> None:
    """Kills the mutant that keys documents by ID alone, so one tenant overwrites the other."""
    other_labels = SourceLabels(tenant_id=OTHER_TENANT, project_id="project-2", source_id="s-2")
    store = InMemoryDocumentLabels()
    store.add_document(TENANT, "d1", connection_id="c", labels=LABELS)
    store.add_document(OTHER_TENANT, "d1", connection_id="c", labels=other_labels)
    store.add_version(TENANT, "v1", document_id="d1", active=True, evidence_point_ids=["p1"])

    assert store.labels_of(TENANT, "d1") == LABELS
    assert store.labels_of(OTHER_TENANT, "d1") == other_labels
    page = await store.page(OTHER_TENANT, "s-2", after=None, limit=10)
    assert page.document_ids == ("d1",)
    assert page.version_ids == ()


@pytest.mark.asyncio
async def test_document_fake_fail_flag_raises_instead_of_returning_empty() -> None:
    """Kills the mutant that returns an empty summary, page or zero when ``fail`` is set."""
    store = InMemoryDocumentLabels(fail=True)

    with pytest.raises(HarborUnavailableError):
        await store.summary(TENANT)
    with pytest.raises(HarborUnavailableError):
        await store.page(TENANT, "source-1", after=None, limit=1)
    with pytest.raises(HarborUnavailableError):
        await store.fill_missing(TENANT, limit=1)
