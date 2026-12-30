"""Exact semantic projection verification and independent build isolation."""

from copy import deepcopy

import pytest

from harborrag_adapters.repositories.graph.falkordb.config import FalkorDBGraphConfig
from harborrag_adapters.repositories.graph.falkordb.topology import FalkorTopologyRepository
from harborrag_adapters.repositories.graph.falkordb.topology_mapping import projection_rows
from harborrag_core.contracts.errors import LabelGap, SourceLabelsInvalidError
from harborrag_core.ingestion.labels import LABEL_PAYLOAD_KEYS, SourceLabels
from harborrag_core.storage import StorageOperationContext
from harborrag_core.topology import (
    CanonicalAssertion,
    CanonicalMention,
    DocumentTopologyBuild,
    EvidenceSpan,
    ExtractedAssertion,
    ExtractedEntity,
)
from harborrag_core.topology.extraction import digest

from ..topology_fixtures import artifact
from .fakes import FakeFalkorDBClient, FakeQueryResult, HeaderItem

pytestmark = pytest.mark.unit

CONTEXT = StorageOperationContext.system("tenant-1")
LABELS = SourceLabels("tenant-1", "prj_topology", "src_topology")
OTHER_LABELS = SourceLabels("tenant-1", "prj_other", "src_other")


def build() -> DocumentTopologyBuild:
    """Return a semantic-v1 build with two entities and one qualified claim."""
    owner = {
        "tenant_id": "tenant-1",
        "build_id": "build-1",
        "document_id": "doc-1",
        "document_version_id": "version-1",
        "chunk_id": "chunk-1",
    }
    mentions = tuple(
        CanonicalMention(
            **owner,
            mention_id=name,
            entity_id=name,
            observation=ExtractedEntity(
                local_id=name,
                name=name,
                entity_type="service",
                span=EvidenceSpan(start=index, end=index + 1, quote=name),
            ),
        )
        for index, name in enumerate(("A", "B"))
    )
    assertion = CanonicalAssertion(
        **owner,
        assertion_id="claim-1",
        subject_entity_id="A",
        object_entity_id="B",
        observation=ExtractedAssertion(
            local_id="claim-1",
            subject_id="A",
            object_id="B",
            predicate="depends_on",
            polarity="negative",
            modality="possible",
            time_qualifier="after 2025",
            span=EvidenceSpan(start=0, end=2, quote="AB"),
        ),
    )
    return DocumentTopologyBuild(
        build_id="build-1",
        job_id="job-1",
        artifact=artifact(),
        chunk_ids=("chunk-1",),
        mentions=mentions,
        assertions=(assertion,),
    )


def repository(client: FakeFalkorDBClient) -> FalkorTopologyRepository:
    """Return a topology repository over the fake client."""
    return FalkorTopologyRepository(FalkorDBGraphConfig(), client=client)  # type: ignore[arg-type]


def result(rows: list[dict]) -> FakeQueryResult:
    """Return the rows as the query result the fake client hands back."""
    keys = list(rows[0]) if rows else []
    return FakeQueryResult(
        [HeaderItem(key) for key in keys], [[row.get(key) for key in keys] for row in rows]
    )


def readback(
    value: DocumentTopologyBuild, labels: SourceLabels = LABELS
) -> tuple[list[dict], list[dict]]:
    """Return what the store reads back after writing the build's v1 rows."""
    nodes, edges = projection_rows(value, "tenant-1", labels=labels)
    return [{"properties": deepcopy(row)} for row in nodes], [
        {
            "properties": {
                key: item for key, item in row.items() if key not in {"source", "target"}
            },
            "source": row["source"],
            "target": row["target"],
            "source_tenant": "tenant-1",
            "target_tenant": "tenant-1",
            "source_build": value.build_id,
            "target_build": value.build_id,
        }
        for row in edges
    ]


@pytest.mark.asyncio
async def test_round_trip_verifies_exact_properties_and_qualified_assertions() -> None:
    """Verify accepts the written rows and the claim keeps its qualifiers."""
    value = build()
    nodes, edges = readback(value)
    client = FakeFalkorDBClient()
    client.read_results = [result(nodes), result(edges)]
    assert await repository(client).verify(value, labels=LABELS, context=CONTEXT)
    claim = next(row["properties"] for row in nodes if row["properties"]["kind"] == "assertion")
    assert (claim["polarity"], claim["modality"], claim["time_qualifier"]) == (
        "negative",
        "possible",
        "after 2025",
    )
    assert "quote" not in claim
    assert all(
        parameters == {"tenant_id": "tenant-1", "build_id": "build-1"}
        for _, parameters in client.read_calls
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "corruption",
    [
        "mutated_node",
        "missing_node",
        "duplicate_node",
        "missing_edge",
        "extra_edge",
        "miswired_edge",
        "foreign_tenant",
        "foreign_build",
        "edge_property",
        "malformed_node",
    ],
)
async def test_verification_rejects_projection_corruption(corruption: str) -> None:
    """Verify fails on any changed, missing, extra or foreign node or edge."""
    value = build()
    nodes, edges = readback(value)
    if corruption == "mutated_node":
        claim = next(row["properties"] for row in nodes if row["properties"]["kind"] == "assertion")
        claim["polarity"] = "affirmative"  # Keep stored payload_sha256 unchanged.
    elif corruption == "missing_node":
        nodes.pop()
    elif corruption == "duplicate_node":
        nodes.append(nodes[0])
    elif corruption == "missing_edge":
        edges.pop()
    elif corruption == "extra_edge":
        edges.append(deepcopy(edges[0]))
    elif corruption == "miswired_edge":
        edges[0]["target"] = "entity:B"
    elif corruption == "foreign_tenant":
        edges[0]["target_tenant"] = "tenant-2"
    elif corruption == "foreign_build":
        edges[0]["target_build"] = "build-2"
    elif corruption == "edge_property":
        edges[0]["properties"]["unexpected"] = "corrupt"
    else:
        nodes[0] = {"missing": "properties"}
    client = FakeFalkorDBClient()
    client.read_results = [result(nodes), result(edges)]
    assert not await repository(client).verify(value, labels=LABELS, context=CONTEXT)


@pytest.mark.asyncio
async def test_writes_and_delete_are_tenant_and_build_scoped() -> None:
    """Every write and the delete name the tenant and the build."""
    client = FakeFalkorDBClient()
    graph = repository(client)
    await graph.write(build(), labels=LABELS, context=CONTEXT)
    await graph.delete_build("build-1", context=CONTEXT)
    assert len(client.write_calls) == 5
    for statement, parameters in client.write_calls[:2]:
        assert "tenant_id: row.tenant_id" in statement
        assert "build_id: row.build_id" in statement
        assert "KnowledgeNode" not in statement
        assert all(
            row["tenant_id"] == "tenant-1" and row["build_id"] == "build-1"
            for row in parameters["rows"]
        )
    statement, parameters = client.write_calls[-1]
    assert "tenant_id: $tenant_id, build_id: $build_id" in statement
    assert parameters == {"tenant_id": "tenant-1", "build_id": "build-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["tenant", "build", "version", "endpoint", "chunk"])
async def test_foreign_or_missing_support_is_rejected_before_any_write(corruption: str) -> None:
    """A claim of another tenant, build or version, or without support, writes nothing."""
    value = build()
    assertion = value.assertions[0]
    field, replacement = {
        "tenant": ("tenant_id", "tenant-2"),
        "build": ("build_id", "build-2"),
        "version": ("document_version_id", "version-2"),
        "endpoint": ("object_entity_id", "foreign-entity"),
        "chunk": ("chunk_id", "foreign-chunk"),
    }[corruption]
    value = value.model_copy(
        update={"assertions": (assertion.model_copy(update={field: replacement}),)}
    )
    client = FakeFalkorDBClient()
    with pytest.raises(ValueError):
        await repository(client).write(value, labels=LABELS, context=CONTEXT)
    assert not client.write_calls


@pytest.mark.acl
@pytest.mark.asyncio
async def test_v1_rows_carry_labels_and_verify_compares_them() -> None:
    """Every v1 record and link carries the labels, and verify checks them.

    Kills the mutants that leave the labels off the v1 rows, and that set only the role
    on a link so its stored properties lack the labels the rows carry.
    """
    value = build()
    client = FakeFalkorDBClient()
    graph = repository(client)

    await graph.write(value, labels=LABELS, context=CONTEXT)

    record_statement, record_parameters = client.write_calls[0]
    link_statement, link_parameters = client.write_calls[1]
    assert "MERGE (n:TopologyRecord" in record_statement
    for row in (*record_parameters["rows"], *link_parameters["rows"]):
        assert {key: row[key] for key in LABEL_PAYLOAD_KEYS} == LABELS.payload()
    for key in LABEL_PAYLOAD_KEYS:
        assert f"r.{key} = row.{key}" in link_statement
    nodes, edges = readback(value)
    client.read_results = [result(nodes), result(edges)]
    assert await graph.verify(value, labels=LABELS, context=CONTEXT)
    client.read_results = [result(nodes), result(edges)]
    assert not await graph.verify(value, labels=OTHER_LABELS, context=CONTEXT)


@pytest.mark.acl
def test_v1_payload_hash_is_unchanged_by_labels() -> None:
    """A v1 record's ``payload_sha256`` hashes its own fields only, never the labels.

    Kills the mutant that merges the labels before hashing, which would change every
    record's hash when a document is relabelled.
    """
    labelled, _ = projection_rows(build(), "tenant-1", labels=LABELS)
    relabelled, _ = projection_rows(build(), "tenant-1", labels=OTHER_LABELS)

    assert [row["payload_sha256"] for row in labelled] == [
        row["payload_sha256"] for row in relabelled
    ]
    for row in labelled:
        own_fields = {
            key: item
            for key, item in row.items()
            if key not in {*LABEL_PAYLOAD_KEYS, "payload_sha256"}
        }
        assert row["payload_sha256"] == digest(own_fields)


@pytest.mark.acl
@pytest.mark.asyncio
async def test_labels_of_another_tenant_are_refused_before_any_topology_write() -> None:
    """Labels whose tenant differs from the storage context write and verify nothing.

    Kills the mutant that stamps whatever labels it is given on the tenant's topology.
    """
    client = FakeFalkorDBClient()
    foreign = SourceLabels("tenant-2", "prj_topology", "src_topology")

    with pytest.raises(SourceLabelsInvalidError) as refused:
        await repository(client).write(build(), labels=foreign, context=CONTEXT)
    with pytest.raises(SourceLabelsInvalidError):
        await repository(client).verify(build(), labels=foreign, context=CONTEXT)

    assert refused.value.gap is LabelGap.DOCUMENT_MISMATCH
    assert not client.write_calls
    assert not client.read_calls


@pytest.mark.asyncio
async def test_delete_rejects_empty_build_id() -> None:
    """A blank build ID deletes nothing."""
    client = FakeFalkorDBClient()
    with pytest.raises(ValueError, match="non-empty"):
        await repository(client).delete_build(" ", context=CONTEXT)
    assert not client.write_calls


@pytest.mark.asyncio
async def test_read_only_connection_does_not_provision_indexes_or_constraints() -> None:
    """A read-only connection writes no index or constraint."""
    client = FakeFalkorDBClient()
    await repository(client).connect(provision=False)
    assert not client.write_calls
