"""Every GraphLabelPort selects, stamps and audits labels alike: the fake and FalkorDB."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Mapping, Sequence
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
from harborrag_adapters.repositories.graph.falkordb.knowledge_support import read_rows
from harborrag_core.contracts.errors import (
    HarborUnavailableError,
    SourceLabelsInvalidError,
    StorageNotFoundError,
)
from harborrag_core.ingestion import GRAPH_SCHEMA_VERSION
from harborrag_core.ingestion.labels import LABEL_PAYLOAD_KEYS, LABEL_TENANT_KEY, SourceLabels
from harborrag_core.ingestion.states import GraphOwnershipScope
from harborrag_core.ports.labels import GraphLabelPort, GraphLabelSelection
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.testing.label_fakes import InMemoryGraphLabels

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

TENANT = "CANARY-TENANT-A"
CANARY_TENANT_B = "CANARY-TENANT-B"
UNWRITTEN_TENANT = "CANARY-UNWRITTEN"
"""A known tenant whose graph nothing has written yet."""
SCOPE = "scope-own"
OTHER_SCOPE = "scope-other"
DOCUMENT = "document-own"
BUILD = "build-own"
LABELS = SourceLabels(TENANT, "prj_graph", "src_own")
OTHER_LABELS = SourceLabels(TENANT, "prj_graph", "src_other")
GONE_LABELS = SourceLabels(TENANT, "prj_graph", "src_gone")
FOREIGN_LABELS = SourceLabels(CANARY_TENANT_B, "prj_graph", "src_own")
SELECTION = GraphLabelSelection(
    version_ids=(f"version-of-{DOCUMENT}",), build_ids=(BUILD,), source_scope_ids=(SCOPE,)
)
BROKEN_PORT = 1
"""A local port nobody listens on: every connection to it is refused."""
BACKENDS = [
    pytest.param("in_memory", marks=pytest.mark.unit),
    pytest.param("falkordb", marks=pytest.mark.integration),
]


class Family(StrEnum):
    """Kind of graph record a seed stores."""

    KNOWLEDGE_NODE = "knowledge_node"
    KNOWLEDGE_RELATION = "knowledge_relation"
    TOPOLOGY_NODE = "topology_node"
    TOPOLOGY_EDGE = "topology_edge"


@dataclass(frozen=True, slots=True)
class SeedRecord:
    """One graph record stored before the port runs.

    Attributes:
        record_id: Node key, relation ID or topology ID of the record.
        family: Kind of record.
        ownership_scope: Lifecycle owner of a knowledge record; None for topology.
        document_id: Document of the record; None for a document-less record.
        source_scope_id: Source scope of a knowledge record.
        placeholder: Whether a knowledge node stands in for another scope's item.
        build_id: Build of a topology record.
        endpoints: Record IDs of a relation's or edge's source and target.
        relation_type: Cypher type of a relation or edge.
        properties: Other properties the record already carries.
        tenant_id: Tenant that owns the record.
    """

    record_id: str
    family: Family
    ownership_scope: GraphOwnershipScope | None = None
    document_id: str | None = None
    source_scope_id: str | None = None
    placeholder: bool | None = None
    build_id: str | None = None
    endpoints: tuple[str, str] = ("", "")
    relation_type: str = ""
    properties: Mapping[str, str] = field(default_factory=dict)
    tenant_id: str = TENANT

    @property
    def document_version_id(self) -> str | None:
        """The one version of the record's document; None for a document-less record."""
        return None if self.document_id is None else f"version-of-{self.document_id}"


TENANT_NODE = SeedRecord(
    "node-tenant",
    Family.KNOWLEDGE_NODE,
    GraphOwnershipScope.TENANT,
    properties={"title": "Tenant", LABEL_TENANT_KEY: TENANT},
)
SCOPE_NODE = SeedRecord(
    "node-scope",
    Family.KNOWLEDGE_NODE,
    GraphOwnershipScope.SOURCE_SCOPE,
    source_scope_id=SCOPE,
    properties={"title": "Space"},
)
VERSION_NODE = SeedRecord(
    "node-version",
    Family.KNOWLEDGE_NODE,
    GraphOwnershipScope.DOCUMENT_VERSION,
    document_id=DOCUMENT,
    source_scope_id=SCOPE,
    properties={"title": "Guide"},
)
PLACEHOLDER = SeedRecord(
    "node-placeholder",
    Family.KNOWLEDGE_NODE,
    GraphOwnershipScope.SOURCE_SCOPE,
    source_scope_id=OTHER_SCOPE,
    placeholder=True,
    properties={"title": "OPS-4", LABEL_TENANT_KEY: TENANT},
)
CONTAINS = SeedRecord(
    "relation-contains",
    Family.KNOWLEDGE_RELATION,
    GraphOwnershipScope.SOURCE_SCOPE,
    source_scope_id=SCOPE,
    endpoints=("node-scope", "node-version"),
    relation_type="CONTAINS",
    properties={"relation_type": "contains"},
)
LINK = SeedRecord(
    "relation-link",
    Family.KNOWLEDGE_RELATION,
    GraphOwnershipScope.DOCUMENT_VERSION,
    document_id=DOCUMENT,
    source_scope_id=SCOPE,
    endpoints=("node-version", "node-placeholder"),
    relation_type="LINKS_TO",
    properties={"relation_type": "links_to"},
)
TENANT_LINK = SeedRecord(
    "relation-tenant",
    Family.KNOWLEDGE_RELATION,
    GraphOwnershipScope.TENANT,
    endpoints=("node-tenant", "node-scope"),
    relation_type="HAS_DATA_SOURCE",
    properties={"relation_type": "has_data_source", LABEL_TENANT_KEY: TENANT},
)
ENTITY = SeedRecord(
    "topology-entity", Family.TOPOLOGY_NODE, build_id=BUILD, properties={"name": "Release plan"}
)
MENTION = SeedRecord(
    "topology-edge",
    Family.TOPOLOGY_EDGE,
    build_id=BUILD,
    endpoints=("node-version", "topology-entity"),
    relation_type="RELATES_TO",
    properties={"evidence": "section 2"},
)
SEED = (
    TENANT_NODE,
    SCOPE_NODE,
    VERSION_NODE,
    PLACEHOLDER,
    CONTAINS,
    LINK,
    TENANT_LINK,
    ENTITY,
    MENTION,
)
"""A Tenant node, own-scope scope and version nodes, an other-scope placeholder, two
relations, a TENANT-owned relation, and one topology entity with an edge whose type is also
a knowledge type. TENANT-owned records and the placeholder carry the tenant label only."""
SELECTED = (
    SCOPE_NODE.record_id,
    VERSION_NODE.record_id,
    CONTAINS.record_id,
    LINK.record_id,
    ENTITY.record_id,
    MENTION.record_id,
)
"""The seed records ``SELECTION`` names under rule GL."""
OTHER_DOCUMENT_NODE = SeedRecord(
    "node-other-document",
    Family.KNOWLEDGE_NODE,
    GraphOwnershipScope.DOCUMENT_VERSION,
    document_id="document-other",
    source_scope_id=SCOPE,
    properties={"title": "Other guide"},
)
"""A record of the selected scope whose document is outside the selection."""
TENANT_RECORDS = (TENANT_NODE, PLACEHOLDER, TENANT_LINK)
"""The seed records rule GL gives the tenant label only."""
PRE_V2_NODE = SeedRecord(
    "node-pre-v2",
    Family.KNOWLEDGE_NODE,
    document_id=DOCUMENT,
    source_scope_id=SCOPE,
    properties={"title": "Old guide"},
)
"""A knowledge node of the selected document written before graph schema v2: no owner."""


def _before_pr7(record: SeedRecord) -> SeedRecord:
    """Return the record as written before PR 7: without the tenant label."""
    properties = {key: value for key, value in record.properties.items() if key != LABEL_TENANT_KEY}
    return replace(record, properties=properties)


def _canary(record: SeedRecord) -> SeedRecord:
    """Return the record as ``CANARY_TENANT_B``'s, with no label and a ``canary-`` ID.

    Relation endpoints are renamed too, so they join the canary's own nodes.
    """
    source, target = record.endpoints
    return replace(
        _before_pr7(record),
        record_id=f"canary-{record.record_id}",
        endpoints=(f"canary-{source}" if source else "", f"canary-{target}" if target else ""),
        tenant_id=CANARY_TENANT_B,
    )


CANARY_RECORDS = tuple(_canary(record) for record in SEED)
"""Every seed record again, unlabelled, as another tenant's: same documents, build, scope."""


def _seeded(*changed: SeedRecord) -> tuple[SeedRecord, ...]:
    """Return the seed with ``changed`` replacing the records of the same ID or added."""
    by_id = {record.record_id: record for record in SEED}
    by_id.update({record.record_id: record for record in changed})
    return tuple(by_id.values())


def _labels_of(properties: Mapping[str, object]) -> dict[str, object]:
    """Return the label properties a record holds."""
    return {key: properties[key] for key in LABEL_PAYLOAD_KEYS if key in properties}


class GraphLabelWorld(Protocol):
    """One graph store behind a ``GraphLabelPort``, with controls that seed and read it."""

    @property
    def port(self) -> GraphLabelPort:
        """The port under test; read it again after ``break_store``."""
        ...

    @property
    def context(self) -> StorageOperationContext:
        """The storage context of the tenant."""
        ...

    async def seed(self, records: Sequence[SeedRecord]) -> None:
        """Store the records, each in the graph its own tenant reads."""
        ...

    async def properties(self, record_id: str, *, tenant_id: str = TENANT) -> dict[str, object]:
        """Return the stored properties of one record of ``tenant_id``."""
        ...

    async def unwritten_graph(self) -> tuple[GraphLabelPort, StorageOperationContext]:
        """Return a port and the context of ``UNWRITTEN_TENANT``, whose graph does not exist."""
        ...

    async def graph_written(self, context: StorageOperationContext) -> bool:
        """Return whether the store now holds a graph for the context's tenant."""
        ...

    async def break_store(self) -> None:
        """Make every later call of the port fail as an unreachable store."""
        ...


class InMemoryGraphWorld:
    """``GraphLabelWorld`` over the in-memory fake.

    Args:
        fake: The fake the port runs on.
    """

    def __init__(self, fake: InMemoryGraphLabels) -> None:
        self._fake = fake
        self._context = StorageOperationContext.system(TENANT)

    @property
    def port(self) -> GraphLabelPort:
        """The fake."""
        return self._fake

    @property
    def context(self) -> StorageOperationContext:
        """The storage context of the tenant."""
        return self._context

    async def seed(self, records: Sequence[SeedRecord]) -> None:
        """Add the records to the fake; nodes and relations alike are records there."""
        builds = {record.record_id: record.build_id for record in records}
        for record in records:
            if record.family in (Family.TOPOLOGY_NODE, Family.TOPOLOGY_EDGE):
                assert record.build_id is not None
                self._fake.add_topology_record(
                    record.tenant_id,
                    record.record_id,
                    build_id=record.build_id,
                    target_build_id=builds.get(record.endpoints[1]),
                    properties=record.properties,
                )
                continue
            self._fake.add_knowledge_record(
                record.tenant_id,
                record.record_id,
                ownership_scope=record.ownership_scope,
                placeholder=record.placeholder,
                document_id=record.document_id,
                document_version_id=record.document_version_id,
                source_scope_id=record.source_scope_id,
                properties=record.properties,
            )

    async def properties(self, record_id: str, *, tenant_id: str = TENANT) -> dict[str, object]:
        """Return the record's properties."""
        return dict(self._fake.properties(tenant_id, record_id))

    async def unwritten_graph(self) -> tuple[GraphLabelPort, StorageOperationContext]:
        """Mark ``UNWRITTEN_TENANT``'s graph as missing in the fake."""
        self._fake.missing_graphs.add(UNWRITTEN_TENANT)
        return self._fake, StorageOperationContext.system(UNWRITTEN_TENANT)

    async def graph_written(self, context: StorageOperationContext) -> bool:
        """Whether the fake no longer marks the tenant's graph as missing."""
        return str(context.tenant_id) not in self._fake.missing_graphs

    async def break_store(self) -> None:
        """Make every later call raise."""
        self._fake.fail = True


_IDENTITY_KEYS = {
    Family.KNOWLEDGE_NODE: "node_key",
    Family.KNOWLEDGE_RELATION: "relation_id",
    Family.TOPOLOGY_NODE: "id",
    Family.TOPOLOGY_EDGE: "id",
}
"""The property that holds a record's ID in FalkorDB, by family."""


def _stored_properties(record: SeedRecord) -> dict[str, object]:
    """Return the property map FalkorDB stores for a seed record, without NULL values."""
    owner: dict[str, object | None] = (
        {"build_id": record.build_id}
        if record.family in (Family.TOPOLOGY_NODE, Family.TOPOLOGY_EDGE)
        else {
            "graph_schema_version": GRAPH_SCHEMA_VERSION,
            "ownership_scope": None
            if record.ownership_scope is None
            else record.ownership_scope.value,
            "document_id": record.document_id,
            "document_version_id": record.document_version_id,
            "source_scope_id": record.source_scope_id,
            "placeholder": record.placeholder,
        }
    )
    stored = {
        _IDENTITY_KEYS[record.family]: record.record_id,
        "tenant_id": record.tenant_id,
        **owner,
        **record.properties,
    }
    return {key: value for key, value in stored.items() if value is not None}


def _seed_statement(record: SeedRecord) -> str:
    """Return the parameterized statement that creates one seed record."""
    match record.family:
        case Family.KNOWLEDGE_NODE:
            return "CREATE (record:KnowledgeNode) SET record = $properties"
        case Family.TOPOLOGY_NODE:
            return "CREATE (record:TopologyRecord:Entity) SET record = $properties"
        case Family.KNOWLEDGE_RELATION | Family.TOPOLOGY_EDGE:
            return (
                "MATCH (source), (target) "
                "WHERE coalesce(source.node_key, source.id) = $source "
                "AND coalesce(target.node_key, target.id) = $target "
                f"CREATE (source)-[record:{record.relation_type}]->(target) "
                "SET record = $properties"
            )


class FalkorGraphWorld:
    """``GraphLabelWorld`` over a fresh ``acl_<hex>`` graph of a disposable FalkorDB.

    Every tenant's records share that graph, as with ``tenant_isolation=False``, so only
    each statement's tenant predicate keeps the tenants apart.

    Args:
        repository: Connected repository whose graph holds the records.
        broken: Repository at a port nobody listens on, used once the store breaks.
        isolated: Repository with one graph per tenant under a fresh namespace prefix,
            where nothing is ever written.
        isolated_prefix: Namespace prefix of ``isolated``'s graphs.
    """

    def __init__(
        self,
        repository: FalkorKnowledgeGraphRepository,
        broken: FalkorKnowledgeGraphRepository,
        isolated: FalkorKnowledgeGraphRepository,
        isolated_prefix: str,
    ) -> None:
        self._repository = repository
        self._broken = broken
        self._isolated = isolated
        self._isolated_prefix = isolated_prefix
        self._port: GraphLabelPort = repository
        self._context = StorageOperationContext.system(TENANT)

    @property
    def port(self) -> GraphLabelPort:
        """The repository, or the broken one after ``break_store``."""
        return self._port

    @property
    def context(self) -> StorageOperationContext:
        """The storage context of the tenant."""
        return self._context

    async def seed(self, records: Sequence[SeedRecord]) -> None:
        """Create the records with parameterized statements, nodes before relations."""
        database = await self._repository.database_for(self._context, write=True)
        for record in records:
            source, target = record.endpoints
            await database.write(
                _seed_statement(record),
                {"properties": _stored_properties(record), "source": source, "target": target},
            )

    async def properties(self, record_id: str, *, tenant_id: str = TENANT) -> dict[str, object]:
        """Return every stored property of the one node or relation of the tenant with this ID."""
        rows = await read_rows(
            await self._repository.database_for(self._context),
            "MATCH (record) WHERE record.tenant_id = $tenant_id "
            "AND coalesce(record.node_key, record.id) = $record_id "
            "RETURN properties(record) AS properties "
            "UNION ALL "
            "MATCH ()-[record]->() WHERE record.tenant_id = $tenant_id "
            "AND coalesce(record.relation_id, record.id) = $record_id "
            "RETURN properties(record) AS properties",
            {"tenant_id": tenant_id, "record_id": record_id},
        )
        (row,) = rows
        return dict(row["properties"])

    async def unwritten_graph(self) -> tuple[GraphLabelPort, StorageOperationContext]:
        """Return the tenant-isolated repository, where no tenant's graph was ever written."""
        return self._isolated, StorageOperationContext.system(UNWRITTEN_TENANT)

    async def graph_written(self, context: StorageOperationContext) -> bool:
        """Whether FalkorDB lists a graph under the isolated repository's prefix."""
        database = await self._repository.database_for(self._context)
        graphs = await database.raw.list_graphs()
        return any(str(name).startswith(self._isolated_prefix) for name in graphs)

    async def break_store(self) -> None:
        """Answer every later call from the repository whose connections are refused."""
        self._port = self._broken

    async def close(self) -> None:
        """Delete the graph and close the three repositories."""
        try:
            database = await self._repository.database_for(self._context, write=True)
            await database.graph.delete()
        finally:
            await self._repository.close()
            await self._broken.close()
            await self._isolated.close()


async def _falkordb_world(url: str) -> FalkorGraphWorld:
    """Connect a world to a fresh ``acl_<hex>`` graph of the FalkorDB at ``url``."""
    parts = urlsplit(url)
    host = parts.hostname or "localhost"
    port = parts.port or 6379
    repository = FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(host=host, port=port, graph_name=f"acl_{secrets.token_hex(6)}")
    )
    broken = FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(host=host, port=BROKEN_PORT, tenant_isolation=True)
    )
    isolated_prefix = f"aclunwritten{secrets.token_hex(6)}"
    isolated = FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(
            host=host, port=port, tenant_isolation=True, namespace_prefix=isolated_prefix
        )
    )
    await repository.connect()
    await isolated.connect()
    return FalkorGraphWorld(repository, broken, isolated, isolated_prefix)


@pytest_asyncio.fixture(params=BACKENDS)
async def graph_labels(request: pytest.FixtureRequest) -> AsyncIterator[GraphLabelWorld]:
    """Yield the parametrized store: the fake, or a fresh graph of a disposable FalkorDB.

    The FalkorDB parameter makes a fresh ``acl_<hex>`` graph per test and deletes it.
    """
    match request.param:
        case "in_memory":
            yield InMemoryGraphWorld(InMemoryGraphLabels())
        case "falkordb":
            world = await _falkordb_world(request.getfixturevalue("acl_falkordb_url"))
            try:
                yield world
            finally:
                await world.close()
        case other:
            raise ValueError(f"unknown graph store {other!r}")


async def test_stamp_labels_selected_records_and_returns_how_many(
    graph_labels: GraphLabelWorld,
) -> None:
    """Every selected record gets the three labels, and the counts agree with the stamp.

    Kills the mutant that leaves a record family out of the stamp or the count, and the
    mutant whose "differs" predicate only looks for a missing label: the version node
    starts with another source's labels and must still be counted and stamped.
    """
    drifted = replace(
        VERSION_NODE, properties={**VERSION_NODE.properties, **OTHER_LABELS.payload()}
    )
    await graph_labels.seed(_seeded(drifted))
    port, context = graph_labels.port, graph_labels.context

    before = await port.count_mislabelled(LABELS, SELECTION, context=context)
    stamped = await port.stamp(LABELS, SELECTION, context=context)
    after = await port.count_mislabelled(LABELS, SELECTION, context=context)

    assert (before, stamped, after) == (len(SELECTED), len(SELECTED), 0)
    for record_id in SELECTED:
        assert _labels_of(await graph_labels.properties(record_id)) == LABELS.payload(), record_id


async def test_second_stamp_returns_zero(graph_labels: GraphLabelWorld) -> None:
    """A second stamp with the same arguments changes nothing.

    Kills the mutant that stamps without the "differs" predicate, which updates every
    selected record on every run.
    """
    await graph_labels.seed(SEED)
    port, context = graph_labels.port, graph_labels.context

    first = await port.stamp(LABELS, SELECTION, context=context)
    second = await port.stamp(LABELS, SELECTION, context=context)

    assert (first, second) == (len(SELECTED), 0)


async def test_stamp_leaves_other_properties_unchanged(graph_labels: GraphLabelWorld) -> None:
    """Stamping adds the three labels to selected records and changes nothing else.

    Kills the mutant that sets a whole property map (``SET n = …``), which erases every
    other property, and the mutant that stamps records outside the selection.
    """
    await graph_labels.seed(SEED)
    before = {record.record_id: await graph_labels.properties(record.record_id) for record in SEED}

    await graph_labels.port.stamp(LABELS, SELECTION, context=graph_labels.context)

    for record_id, stored in before.items():
        expected = {**stored, **LABELS.payload()} if record_id in SELECTED else stored
        assert await graph_labels.properties(record_id) == expected, record_id


async def test_stamp_never_touches_a_placeholder(graph_labels: GraphLabelWorld) -> None:
    """A placeholder keeps its tenant-only label when its own scope is backfilled (rule GL).

    Kills the mutant that drops the placeholder filter, which stamps a stand-in with
    whatever source the page names.
    """
    await graph_labels.seed(SEED)
    port, context = graph_labels.port, graph_labels.context
    before = await graph_labels.properties(PLACEHOLDER.record_id)
    other_scope = GraphLabelSelection(source_scope_ids=(OTHER_SCOPE,))

    mislabelled = await port.count_mislabelled(OTHER_LABELS, other_scope, context=context)
    stamped = await port.stamp(OTHER_LABELS, other_scope, context=context)

    assert (mislabelled, stamped) == (0, 0)
    assert await graph_labels.properties(PLACEHOLDER.record_id) == before


async def test_scope_selection_skips_records_of_unselected_documents(
    graph_labels: GraphLabelWorld,
) -> None:
    """A record whose document is outside the selection is not selected through its scope.

    Kills the mutant that drops ``document_id IS NULL`` from the scope branch: every
    record of a selected scope would then be stamped, so when two sources share a scope
    one source's labels land on the other source's documents.
    """
    await graph_labels.seed(_seeded(OTHER_DOCUMENT_NODE))
    port, context = graph_labels.port, graph_labels.context
    before = await graph_labels.properties(OTHER_DOCUMENT_NODE.record_id)

    mislabelled = await port.count_mislabelled(LABELS, SELECTION, context=context)
    stamped = await port.stamp(LABELS, SELECTION, context=context)

    assert (mislabelled, stamped) == (len(SELECTED), len(SELECTED))
    assert await graph_labels.properties(OTHER_DOCUMENT_NODE.record_id) == before


async def test_labels_of_another_tenant_are_refused(graph_labels: GraphLabelWorld) -> None:
    """Labels that name another tenant than the context raise and change no record.

    Kills the mutant that drops the tenant check from the fake or the adapter, which would
    stamp another tenant's labels on this tenant's records.
    """
    await graph_labels.seed(SEED)
    port, context = graph_labels.port, graph_labels.context
    before = {record.record_id: await graph_labels.properties(record.record_id) for record in SEED}

    with pytest.raises(SourceLabelsInvalidError):
        await port.count_mislabelled(FOREIGN_LABELS, SELECTION, context=context)
    with pytest.raises(SourceLabelsInvalidError):
        await port.stamp(FOREIGN_LABELS, SELECTION, context=context)

    for record_id, stored in before.items():
        assert await graph_labels.properties(record_id) == stored, record_id


async def test_count_unlabelled_ignores_placeholders_and_tenant_records(
    graph_labels: GraphLabelWorld,
) -> None:
    """Placeholders and TENANT-owned records with the tenant label alone are not counted.

    Only the records rule GL gives all three labels need a known source, topology ones
    included.

    Kills the mutant that requires a source label on placeholders, after which verify fails
    forever once any page links across sources. Also kills the mutants that require one on
    TENANT-owned records or leave TopologyRecord nodes and edges out.
    """
    await graph_labels.seed(SEED)
    port, context = graph_labels.port, graph_labels.context
    known = {LABELS.source_id}

    before = await port.count_unlabelled(known_source_ids=known, context=context)
    await port.stamp(LABELS, SELECTION, context=context)
    after = await port.count_unlabelled(known_source_ids=known, context=context)

    assert (before, after) == (len(SELECTED), 0)


async def test_stamp_gives_tenant_records_the_tenant_label_only(
    graph_labels: GraphLabelWorld,
) -> None:
    """The tenant-record stamp gives TENANT-owned records and placeholders the tenant label.

    They get nothing else, and the source stamp leaves them alone.

    Kills the mutant that gives them the project and source labels too, which claims a
    shared record for one source. Kills the mutant that attributes tenant records to a
    source, by stamping them with a source's selection.
    """
    await graph_labels.seed(_seeded(*(_before_pr7(record) for record in TENANT_RECORDS)))
    port, context = graph_labels.port, graph_labels.context
    before = {
        record.record_id: await graph_labels.properties(record.record_id)
        for record in TENANT_RECORDS
    }

    source_stamp = await port.stamp(LABELS, SELECTION, context=context)
    untouched = {record_id: await graph_labels.properties(record_id) for record_id in before}
    mislabelled = await port.count_tenant_records_mislabelled(context=context)
    stamped = await port.stamp_tenant_records(context=context)
    again = await port.stamp_tenant_records(context=context)

    assert source_stamp == len(SELECTED)
    assert untouched == before
    assert (mislabelled, stamped, again) == (len(TENANT_RECORDS), len(TENANT_RECORDS), 0)
    for record_id, stored in before.items():
        expected = {**stored, LABEL_TENANT_KEY: TENANT}
        assert await graph_labels.properties(record_id) == expected, record_id


async def test_tenant_records_without_the_tenant_label_are_counted_by_their_own_count_only(
    graph_labels: GraphLabelWorld,
) -> None:
    """A TENANT-owned record or placeholder without the tenant label is counted once.

    Kills the mutant that also counts them in ``count_unlabelled``, so verify reports each
    of them twice; and the mutant that counts them in neither, so verify would pass a graph
    whose shared records the backfill never reached.
    """
    await graph_labels.seed(_seeded(*(_before_pr7(record) for record in TENANT_RECORDS)))
    port, context = graph_labels.port, graph_labels.context
    known = {LABELS.source_id}
    await port.stamp(LABELS, SELECTION, context=context)

    lacking = await port.count_tenant_records_mislabelled(context=context)
    unlabelled = await port.count_unlabelled(known_source_ids=known, context=context)

    assert (lacking, unlabelled) == (len(TENANT_RECORDS), 0)


async def test_count_unlabelled_counts_every_unlabelled_record_outside_the_reported_ones(
    graph_labels: GraphLabelWorld,
) -> None:
    """The selection's count and the tenant-wide one share out the unlabelled records.

    Beside the selection's own records there are one of another document in the selected
    scope, one with neither document nor scope, one of another build, and an edge of the
    selected build into that other build.

    Kills the mutants that leave out every record of a reported scope, a record without
    a document, scope or build, or an edge whose target is of another build, which the
    selection does not reach: each would be counted nowhere.
    """
    ownerless = replace(SCOPE_NODE, record_id="node-ownerless", source_scope_id=None)
    other_entity = replace(ENTITY, record_id="topology-other", build_id="build-other")
    crossing = replace(
        MENTION, record_id="edge-crossing", endpoints=(ENTITY.record_id, other_entity.record_id)
    )
    unselected = (OTHER_DOCUMENT_NODE, ownerless, other_entity, crossing)
    await graph_labels.seed(_seeded(*unselected))
    port, context = graph_labels.port, graph_labels.context
    known = {LABELS.source_id}

    every = await port.count_unlabelled(known_source_ids=known, context=context)
    selected = await port.count_mislabelled(LABELS, SELECTION, context=context)
    rest = await port.count_unlabelled(known_source_ids=known, reported=SELECTION, context=context)

    assert every == len(SELECTED) + len(unselected)
    assert (selected, rest) == (len(SELECTED), len(unselected))


async def test_an_edge_between_two_builds_reported_apart_is_still_counted(
    graph_labels: GraphLabelWorld,
) -> None:
    """An unlabelled edge from one build into another is in neither build's own count.

    ``reported`` merges both selections, so it names both builds although no count held the
    edge. Kills the mutant that leaves out an edge whose two builds are both reported: it
    would be counted nowhere, and verify would pass.
    """
    other_entity = replace(ENTITY, record_id="topology-other", build_id="build-other")
    crossing = replace(
        MENTION, record_id="edge-crossing", endpoints=(ENTITY.record_id, other_entity.record_id)
    )
    await graph_labels.seed((ENTITY, other_entity, crossing))
    port, context = graph_labels.port, graph_labels.context
    builds = (BUILD, "build-other")

    apart = [
        await port.count_mislabelled(
            LABELS, GraphLabelSelection(build_ids=(build,)), context=context
        )
        for build in builds
    ]
    rest = await port.count_unlabelled(
        known_source_ids={LABELS.source_id},
        reported=GraphLabelSelection(build_ids=builds),
        context=context,
    )

    assert (apart, rest) == ([1, 1], 1)


async def test_count_unlabelled_counts_an_orphan_record_of_an_unknown_source(
    graph_labels: GraphLabelWorld,
) -> None:
    """A record labelled with a source PostgreSQL no longer has is counted as unlabelled.

    Kills the mutant that counts only records missing ``harbor_source_id`` and drops the
    ``NOT IN $known_source_ids`` test, which would let orphans of a deleted source pass.
    """
    orphan_node = SeedRecord(
        "node-orphan",
        Family.KNOWLEDGE_NODE,
        GraphOwnershipScope.DOCUMENT_VERSION,
        document_id="document-gone",
        source_scope_id="scope-gone",
        properties=GONE_LABELS.payload(),
    )
    orphan_entity = SeedRecord(
        "topology-orphan",
        Family.TOPOLOGY_NODE,
        build_id="build-gone",
        properties=GONE_LABELS.payload(),
    )
    await graph_labels.seed(_seeded(orphan_node, orphan_entity))
    port, context = graph_labels.port, graph_labels.context
    await port.stamp(LABELS, SELECTION, context=context)

    unlabelled = await port.count_unlabelled(known_source_ids={LABELS.source_id}, context=context)

    assert unlabelled == 2


async def test_store_failure_raises_instead_of_returning_zero(
    graph_labels: GraphLabelWorld,
) -> None:
    """Every method raises when the store fails, and never answers 0 (ERR-1, ERR-2).

    Kills the mutant where the fake ignores its ``fail`` flag and answers a count, which
    verify would read as a fully labelled graph. On FalkorDB it also kills the mutant
    where the client builds its vendor connection outside ``_translated``: the refused
    connection then escapes as a redis error the engine cannot classify as transient.
    """
    await graph_labels.seed(SEED)
    await graph_labels.break_store()
    port, context = graph_labels.port, graph_labels.context

    with pytest.raises(HarborUnavailableError):
        await port.count_mislabelled(LABELS, SELECTION, context=context)
    with pytest.raises(HarborUnavailableError):
        await port.stamp(LABELS, SELECTION, context=context)
    with pytest.raises(HarborUnavailableError):
        await port.count_unlabelled(known_source_ids={LABELS.source_id}, context=context)


async def test_records_of_another_tenant_are_never_counted_or_changed(
    graph_labels: GraphLabelWorld,
) -> None:
    """Counts and stamps of one tenant never reach another tenant's records in a shared graph.

    ``CANARY_TENANT_B``'s records repeat the seed, unlabelled, with the same documents,
    build and scope, so each would be counted and stamped without the tenant predicate.

    Kills the mutant "tenant_id filter dropped from a graph label statement": with one
    graph for every tenant (``tenant_isolation=False``), every count, stamp and audit would
    then reach ``CANARY_TENANT_B``'s records and stamp them with this tenant's labels.
    """
    await graph_labels.seed(_seeded(*(_before_pr7(record) for record in TENANT_RECORDS)))
    await graph_labels.seed(CANARY_RECORDS)
    port, context = graph_labels.port, graph_labels.context
    known = {LABELS.source_id}
    before = {
        record.record_id: await graph_labels.properties(record.record_id, tenant_id=CANARY_TENANT_B)
        for record in CANARY_RECORDS
    }

    counted = (
        await port.count_mislabelled(LABELS, SELECTION, context=context),
        await port.count_tenant_records_mislabelled(context=context),
        await port.count_unlabelled(known_source_ids=known, context=context),
    )
    stamped = (
        await port.stamp(LABELS, SELECTION, context=context),
        await port.stamp_tenant_records(context=context),
    )
    after = await port.count_unlabelled(known_source_ids=known, context=context)

    assert counted == (len(SELECTED), len(TENANT_RECORDS), len(SELECTED))
    assert stamped == (len(SELECTED), len(TENANT_RECORDS))
    assert after == 0
    for record_id, stored in before.items():
        assert await graph_labels.properties(record_id, tenant_id=CANARY_TENANT_B) == stored


async def test_reads_of_a_graph_never_written_raise_not_found_and_create_nothing(
    graph_labels: GraphLabelWorld,
) -> None:
    """A known tenant whose graph was never written gets ``StorageNotFoundError`` from reads.

    FalkorDB answers a read of a missing graph key with "Invalid graph operation on empty
    key". The read creates no graph.

    Kills the mutant that lets that error through untranslated, which the CLI reports as
    ``internal_error``; and the mutant that answers 0 for it, which would let verify pass a
    tenant whose graph is missing although it has documents.
    """
    port, context = await graph_labels.unwritten_graph()
    labels = SourceLabels(UNWRITTEN_TENANT, "prj_graph", "src_own")

    with pytest.raises(StorageNotFoundError):
        await port.count_mislabelled(labels, SELECTION, context=context)
    with pytest.raises(StorageNotFoundError):
        await port.count_unlabelled(known_source_ids={labels.source_id}, context=context)
    with pytest.raises(StorageNotFoundError):
        await port.count_tenant_records_mislabelled(context=context)

    assert not await graph_labels.graph_written(context)


async def test_a_knowledge_record_without_an_owner_is_never_counted_or_stamped(
    graph_labels: GraphLabelWorld,
) -> None:
    """A knowledge record written before graph schema v2, with no owner, is left alone.

    Cypher reads ``ownership_scope <> 'TENANT'`` as NULL for it, so it is in neither the
    all-labels group nor the tenant-label group, even under a selected document.

    Kills the fake's mutant that reads a missing ``ownership_scope`` as needing all three
    labels, after which the fake stamps and audits a record FalkorDB leaves alone.
    """
    await graph_labels.seed(_seeded(PRE_V2_NODE))
    port, context = graph_labels.port, graph_labels.context
    before = await graph_labels.properties(PRE_V2_NODE.record_id)

    mislabelled = await port.count_mislabelled(LABELS, SELECTION, context=context)
    stamped = await port.stamp(LABELS, SELECTION, context=context)
    tenant_records = await port.count_tenant_records_mislabelled(context=context)
    unlabelled = await port.count_unlabelled(known_source_ids={LABELS.source_id}, context=context)

    assert (mislabelled, stamped) == (len(SELECTED), len(SELECTED))
    assert (tenant_records, unlabelled) == (0, 0)
    assert await graph_labels.properties(PRE_V2_NODE.record_id) == before
