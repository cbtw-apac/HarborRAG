"""``labels verify`` reports each badly labelled graph record once: in memory and on FalkorDB.

Each test runs the real backfill in VERIFY mode over documents and points that are fully
labelled, and over a graph that holds the test's records only, so every graph gap of the
report comes from a record the test added.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlsplit

import pytest
import pytest_asyncio

from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
)
from harborrag_core.ingestion.labels import LABEL_SOURCE_KEY, SourceLabels
from harborrag_core.ingestion.states import GraphOwnershipScope
from harborrag_core.ports.labels import GraphLabelPort, GraphLabelSelection
from harborrag_core.storage import StorageOperationContext
from harborrag_core.testing.label_fakes import (
    InMemoryDocumentLabels,
    InMemoryGraphLabels,
    InMemoryVectorPayloads,
)
from harborrag_engine.ingestion.maintenance import (
    BackfillMode,
    LabelBackfillRequest,
    SourceLabelBackfill,
)
from harborrag_engine.ingestion.projections.vector import EVIDENCE_INDEX

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

TENANT = "CANARY-TENANT-A"
LABELS = SourceLabels(TENANT, "prj_verify", "src_known")
OTHER_LABELS = SourceLabels(TENANT, "prj_verify", "src_other")
GONE_LABELS = SourceLabels(TENANT, "prj_verify", "src_gone")
NULL_SOURCE: Mapping[str, str | None] = {**LABELS.payload(), LABEL_SOURCE_KEY: None}
"""Labels whose source is written as null."""
DOCUMENT = "document-known"
UNMAPPED_DOCUMENT = "document-unmapped"
GONE_DOCUMENT = "document-gone"
SCOPE = "scope-known"
SHARED_SCOPE = "scope-shared"
GONE_SCOPE = "scope-gone"
BUILD = "build-known"
GONE_BUILD = "build-gone"
IN_SOURCE_ROW = f"graph_mislabelled:{LABELS.source_id}"
IN_TENANT_RECORDS = "graph_mislabelled:tenant_records"
IN_UNLABELLED = "unlabelled_graph_records"
BACKENDS = [
    pytest.param("in_memory", marks=pytest.mark.unit),
    pytest.param("falkordb", marks=pytest.mark.integration),
]


class Kind(StrEnum):
    """What a graph record is."""

    NODE = "node"
    RELATION = "relation"
    TOPOLOGY_NODE = "topology_node"
    TOPOLOGY_EDGE = "topology_edge"


KNOWLEDGE_KINDS = (Kind.NODE, Kind.RELATION)
TOPOLOGY_KINDS = (Kind.TOPOLOGY_NODE, Kind.TOPOLOGY_EDGE)


@dataclass(frozen=True, slots=True)
class GraphRecord:
    """One graph record of the tenant.

    Attributes:
        kind: What the record is.
        ownership_scope: Lifecycle owner of a knowledge record; None for topology.
        document_id: Document of a knowledge record; None for a document-less one.
        document_version_id: Version of that document; None when the record names none.
        source_scope_id: Source scope of a knowledge record.
        placeholder: Whether a knowledge record stands in for another scope's item.
        build_id: Build of a topology record.
        labels: The label properties it carries; None writes the property as null.
    """

    kind: Kind = Kind.NODE
    ownership_scope: GraphOwnershipScope | None = None
    document_id: str | None = None
    document_version_id: str | None = None
    source_scope_id: str | None = None
    placeholder: bool | None = None
    build_id: str | None = None
    labels: Mapping[str, str | None] = field(default_factory=dict)


def _version_of(document_id: str) -> str:
    """Return the one version PostgreSQL has of a document."""
    return f"version-of-{document_id}"


def _of_document(document_id: str, labels: Mapping[str, str | None] | None = None) -> GraphRecord:
    """Return a record of a document's own version, in the known source's scope."""
    return GraphRecord(
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        document_id=document_id,
        document_version_id=_version_of(document_id),
        source_scope_id=SCOPE,
        labels=labels or {},
    )


def _of_scope(source_scope_id: str) -> GraphRecord:
    """Return an unlabelled record that belongs to a source scope and to no document."""
    return GraphRecord(
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE, source_scope_id=source_scope_id
    )


KNOWLEDGE_DEFECTS: Mapping[str, tuple[GraphRecord, str]] = {
    "tenant_owned": (GraphRecord(ownership_scope=GraphOwnershipScope.TENANT), IN_TENANT_RECORDS),
    "placeholder": (replace(_of_scope(SCOPE), placeholder=True), IN_TENANT_RECORDS),
    "known_document": (_of_document(DOCUMENT), IN_SOURCE_ROW),
    "known_document_null_source": (_of_document(DOCUMENT, NULL_SOURCE), IN_SOURCE_ROW),
    "known_document_unknown_source": (
        _of_document(DOCUMENT, GONE_LABELS.payload()),
        IN_SOURCE_ROW,
    ),
    "known_scope": (_of_scope(SCOPE), IN_SOURCE_ROW),
    "unknown_document": (_of_document(GONE_DOCUMENT), IN_UNLABELLED),
    "unknown_document_null_source": (_of_document(GONE_DOCUMENT, NULL_SOURCE), IN_UNLABELLED),
    "unknown_document_unknown_source": (
        _of_document(GONE_DOCUMENT, GONE_LABELS.payload()),
        IN_UNLABELLED,
    ),
    "unmapped_document": (_of_document(UNMAPPED_DOCUMENT), IN_UNLABELLED),
    "purged_version": (
        replace(_of_document(DOCUMENT), document_version_id="version-purged"),
        IN_UNLABELLED,
    ),
    "no_version": (replace(_of_document(DOCUMENT), document_version_id=None), IN_UNLABELLED),
    "unknown_scope": (_of_scope(GONE_SCOPE), IN_UNLABELLED),
}
"""Each way a knowledge record lacks its label, and the one gap that must count it."""
TOPOLOGY_DEFECTS: Mapping[str, tuple[GraphRecord, str]] = {
    "known_build": (GraphRecord(build_id=BUILD), IN_SOURCE_ROW),
    "known_build_null_source": (GraphRecord(build_id=BUILD, labels=NULL_SOURCE), IN_SOURCE_ROW),
    "unknown_build": (GraphRecord(build_id=GONE_BUILD), IN_UNLABELLED),
    "unknown_build_null_source": (
        GraphRecord(build_id=GONE_BUILD, labels=NULL_SOURCE),
        IN_UNLABELLED,
    ),
    "unknown_build_unknown_source": (
        GraphRecord(build_id=GONE_BUILD, labels=GONE_LABELS.payload()),
        IN_UNLABELLED,
    ),
}
"""Each way a topology record lacks its label, and the one gap that must count it."""
DEFECTS = {
    f"{kind.value}-{name}": (replace(record, kind=kind), gap)
    for kinds, defects in (
        (KNOWLEDGE_KINDS, KNOWLEDGE_DEFECTS),
        (TOPOLOGY_KINDS, TOPOLOGY_DEFECTS),
    )
    for kind in kinds
    for name, (record, gap) in defects.items()
}
"""Every defect as a node and as a relation, by the ID its test shows."""


class Graph(Protocol):
    """A tenant's graph a test can add records to."""

    @property
    def port(self) -> GraphLabelPort:
        """The label port over the graph."""
        ...

    async def add(self, records: Sequence[GraphRecord]) -> None:
        """Store the records."""
        ...


class InMemoryGraph:
    """``Graph`` over the in-memory fake."""

    def __init__(self) -> None:
        self._fake = InMemoryGraphLabels()

    @property
    def port(self) -> GraphLabelPort:
        """The fake."""
        return self._fake

    async def add(self, records: Sequence[GraphRecord]) -> None:
        """Add the records; the fake has no null, so a null label is a missing one."""
        for record in records:
            record_id = secrets.token_hex(8)
            labels = {key: value for key, value in record.labels.items() if value is not None}
            if record.build_id is not None:
                self._fake.add_topology_record(
                    TENANT, record_id, build_id=record.build_id, properties=labels
                )
                continue
            self._fake.add_knowledge_record(
                TENANT,
                record_id,
                ownership_scope=record.ownership_scope,
                placeholder=record.placeholder,
                document_id=record.document_id,
                document_version_id=record.document_version_id,
                source_scope_id=record.source_scope_id,
                properties=labels,
            )


_CREATE = {
    Kind.NODE: "CREATE (record:KnowledgeNode)",
    Kind.RELATION: "CREATE (:Endpoint)-[record:CONTAINS]->(:Endpoint)",
    Kind.TOPOLOGY_NODE: "CREATE (record:TopologyRecord:Entity)",
    Kind.TOPOLOGY_EDGE: (
        "CREATE (:Endpoint)-[record:RELATES_TO]->(:TopologyRecord {build_id: $build_id})"
    ),
}
"""How each kind is created; an endpoint names no tenant, so no statement counts it."""


class FalkorGraph:
    """``Graph`` over a fresh graph of the disposable FalkorDB.

    Args:
        repository: The connected repository, whose graph the test owns.
    """

    def __init__(self, repository: FalkorKnowledgeGraphRepository) -> None:
        self._repository = repository
        self._context = StorageOperationContext.system(TENANT)

    @property
    def port(self) -> GraphLabelPort:
        """The repository."""
        return self._repository

    async def add(self, records: Sequence[GraphRecord]) -> None:
        """Create each record with its properties, nulls included."""
        database = await self._repository.database_for(self._context, write=True)
        for record in records:
            properties = {
                "tenant_id": TENANT,
                "ownership_scope": record.ownership_scope and record.ownership_scope.value,
                "document_id": record.document_id,
                "document_version_id": record.document_version_id,
                "source_scope_id": record.source_scope_id,
                "placeholder": record.placeholder,
                "build_id": record.build_id,
                **record.labels,
            }
            await database.write(
                f"{_CREATE[record.kind]} SET record = $properties",
                {"properties": properties, "build_id": record.build_id},
            )

    async def close(self) -> None:
        """Delete the graph and close the repository."""
        try:
            database = await self._repository.database_for(self._context, write=True)
            await database.write("CREATE (:Endpoint)", {})
            await database.graph.delete()
        finally:
            await self._repository.close()


@pytest_asyncio.fixture(params=BACKENDS)
async def graph(request: pytest.FixtureRequest) -> AsyncIterator[Graph]:
    """Yield an empty graph: the fake, or a fresh ``acl_<hex>`` graph that is deleted after."""
    if request.param == "in_memory":
        yield InMemoryGraph()
        return
    parts = urlsplit(request.getfixturevalue("acl_falkordb_url"))
    repository = FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(
            host=parts.hostname or "localhost",
            port=parts.port or 6379,
            graph_name=f"acl_{secrets.token_hex(6)}",
        )
    )
    await repository.connect()
    live = FalkorGraph(repository)
    try:
        yield live
    finally:
        await live.close()


def _documents() -> InMemoryDocumentLabels:
    """Return two labelled sources, the known one with a document, and an unmapped document.

    Both sources were ingested under ``SHARED_SCOPE`` once.
    """
    documents = InMemoryDocumentLabels()
    for labels in (LABELS, OTHER_LABELS):
        connection_id, document_id = f"conn-{labels.source_id}", f"document-of-{labels.source_id}"
        documents.add_source(connection_id, labels)
        documents.add_scope(TENANT, SHARED_SCOPE, connection_id=connection_id)
        document_id = DOCUMENT if labels is LABELS else document_id
        documents.add_document(
            TENANT,
            document_id,
            connection_id=connection_id,
            source_scope_id=SCOPE if labels is LABELS else "scope-other",
            labels=labels,
        )
        documents.add_version(
            TENANT, _version_of(document_id), document_id=document_id, active=True
        )
    documents.add_build(TENANT, BUILD, document_id=DOCUMENT)
    documents.add_document(TENANT, UNMAPPED_DOCUMENT, connection_id="ghost")
    documents.add_version(
        TENANT, _version_of(UNMAPPED_DOCUMENT), document_id=UNMAPPED_DOCUMENT, active=True
    )
    return documents


async def _graph_gaps(graph: Graph) -> dict[str, int]:
    """Verify the whole tenant and return the count of each graph gap by its name."""
    vectors = InMemoryVectorPayloads()
    vectors.add_point(
        TENANT, EVIDENCE_INDEX, "point-elsewhere", vector=(1.0,), payload=LABELS.payload()
    )
    backfill = SourceLabelBackfill(documents=_documents(), vectors=vectors, graph=graph.port)
    report = await backfill.run(LabelBackfillRequest(TENANT, BackfillMode.VERIFY))
    found = [gap.replace(" ", ":").rpartition(":") for gap in report.gaps if "graph" in gap]
    return {name: int(count) for name, _, count in found}


@pytest.mark.parametrize(("record", "gap"), DEFECTS.values(), ids=DEFECTS)
async def test_verify_reports_a_badly_labelled_record_exactly_once(
    graph: Graph, record: GraphRecord, gap: str
) -> None:
    """One record without its label is one gap: its source's, the tenant records' or neither's.

    Kills the mutants that count a record under two gaps: the tenant-wide count reading
    the tenant's own records again, or the records of a source's page or scope. Kills the
    mutants that count it under none, which let verify pass: the tenant-wide count
    leaving out every record of a known scope although no page selects its document, of a
    document PostgreSQL knows although it has no labels there, or whose version or label
    is null, for which ``NOT ... IN`` is null in Cypher.
    """
    await graph.add([record])

    assert await _graph_gaps(graph) == {gap: 1}


async def test_verify_reports_every_defect_of_one_graph_once(graph: Graph) -> None:
    """The gaps of a graph with every defect at once add up to its records.

    Kills the mutant that excludes a gap's records by subtracting its count from the
    tenant's total: the record that carries another known source's label is in its source's
    count but never was in the total, so one orphan would go unreported.
    """
    mislabelled = _of_document(DOCUMENT, OTHER_LABELS.payload())
    await graph.add([*(record for record, _ in DEFECTS.values()), mislabelled])
    expected = {IN_SOURCE_ROW: 1, IN_TENANT_RECORDS: 0, IN_UNLABELLED: 0}
    for _, gap in DEFECTS.values():
        expected[gap] += 1

    found = await _graph_gaps(graph)

    assert found == expected
    assert sum(found.values()) == len(DEFECTS) + 1


async def test_an_orphan_is_reported_beside_a_record_of_a_shared_scope(graph: Graph) -> None:
    """A scope two sources share never hides an orphan.

    Each of the two sources counts the shared scope's record, because each would label it.
    The tenant-wide count leaves it out once and still counts the orphan.

    Kills the mutant that subtracts what each source's scope holds: the shared record is
    then taken off twice, and the orphan with it.
    """
    await graph.add([_of_scope(SHARED_SCOPE), _of_document(GONE_DOCUMENT)])

    assert await _graph_gaps(graph) == {
        IN_SOURCE_ROW: 1,
        f"graph_mislabelled:{OTHER_LABELS.source_id}": 1,
        IN_UNLABELLED: 1,
    }


async def test_a_record_written_after_its_page_was_counted_is_reported(
    graph: Graph, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify reports a record that an ingestion writes between the two graph counts.

    Kills the mutant that leaves out every page and scope the run counted, those without a
    mislabelled record included: neither count then holds the record, and verify passes.
    """
    count_unlabelled = type(graph.port).count_unlabelled

    async def _write_then_count(
        port: GraphLabelPort,
        *,
        known_source_ids: Collection[str],
        reported: GraphLabelSelection,
        context: StorageOperationContext,
    ) -> int:
        await graph.add([_of_document(DOCUMENT)])
        return await count_unlabelled(
            port, known_source_ids=known_source_ids, reported=reported, context=context
        )

    await graph.add([_of_document(DOCUMENT, LABELS.payload())])
    monkeypatch.setattr(type(graph.port), "count_unlabelled", _write_then_count)

    assert await _graph_gaps(graph) == {IN_UNLABELLED: 1}


async def test_verify_reports_no_graph_gap_for_labelled_records(graph: Graph) -> None:
    """A record of each kind with its labels is no gap, so the counts above are not noise."""
    tenant_label = {key: value for key, value in LABELS.payload().items() if value == TENANT}
    await graph.add(
        [
            *(replace(_of_document(DOCUMENT, LABELS.payload()), kind=k) for k in KNOWLEDGE_KINDS),
            *(GraphRecord(k, build_id=BUILD, labels=LABELS.payload()) for k in TOPOLOGY_KINDS),
            GraphRecord(ownership_scope=GraphOwnershipScope.TENANT, labels=tenant_label),
        ]
    )

    assert await _graph_gaps(graph) == {}
