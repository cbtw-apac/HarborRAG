"""Projection repair reuses the active canonical document and representations."""

from dataclasses import replace
from pathlib import Path

import pytest

from harborrag_adapters.repositories.object_store import MemoryObjectStore
from harborrag_core.chunking import ConnectorType
from harborrag_core.domain.raw_document import RawDocument
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion import SourceAdmissionDecision
from harborrag_engine.ingestion.projections.graph import graph_state
from harborrag_engine.ingestion.release.models import DocumentReleaseRequest
from harborrag_runtime.testing.deterministic_embedder import DeterministicEmbedClient

from ...fixtures.connectors import SourceConnector, TextParser
from ...fixtures.release import (
    ReleaseResources,
    build_control_plane,
    build_release_service,
    release_request,
)
from ...fixtures.storage import InMemoryKnowledgeGraph, InMemoryVectorRepository


@pytest.mark.asyncio
async def test_force_reprocess_restores_missing_active_vector_projection(
    tmp_path: Path,
) -> None:
    control = build_control_plane(tmp_path)
    store = MemoryObjectStore()
    connector = SourceConnector()
    parser = TextParser()
    embed = DeterministicEmbedClient()
    vectors = InMemoryVectorRepository()
    graph = InMemoryKnowledgeGraph()
    async with control, store:
        service = build_release_service(
            ReleaseResources(control, store, parser, embed, vectors, graph)
        )
        await service.provision(tenant_id="default")
        first = await service.release(release_request(source_version="1"), connector)
        first_version = first.document_version_id
        embedded = len(embed.inputs)
        vectors.points["evidence"].clear()

        restored = await service.release(
            release_request(source_version="1", force_reprocess=True), connector
        )

        active = await control.document_versions.active_snapshot(first.document_id)
        assert restored.published is True
        assert restored.decision == SourceAdmissionDecision.FORCE_REPROCESS
        assert restored.document_version_id == first_version
        assert restored.evidence_chunks >= 1
        assert vectors.points["evidence"]
        assert len(embed.inputs) == embedded
        assert active is not None and str(active.document_version_id) == first_version


class _LinkedConnector(SourceConnector):
    """Connector double whose document carries a source link no citation may show."""

    def load(self, record: SourceRecord) -> RawDocument:
        """Return the record's document with an object-store link as its page."""
        document = super().load(record)
        document.metadata["url"] = "s3://bucket/key"
        return document


def _wiki_request(*, force_reprocess: bool = False) -> DocumentReleaseRequest:
    """Return a release request of a connector whose links the graph stores."""
    request = release_request(source_version="1", force_reprocess=force_reprocess)
    identity = request.source_identity.model_copy(
        update={"connector_type": ConnectorType.CONFLUENCE}
    )
    return replace(request, source_identity=identity)


@pytest.mark.asyncio
async def test_force_reprocess_accepts_a_graph_stored_under_an_older_link_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version whose stored graph holds a link the rule now refuses can still be repaired.

    The stored graph is immutable and the link does not change the version ID, so the
    rebuilt graph differs from the stored one under the same key.

    Kills: refusing the rebuilt graph as a conflict, which fails every forced sync of a
    document released before the link rule applied.
    """
    control = build_control_plane(tmp_path)
    store = MemoryObjectStore()
    graph = InMemoryKnowledgeGraph()
    connector = _LinkedConnector()
    async with control, store:
        service = build_release_service(
            ReleaseResources(
                control,
                store,
                TextParser(),
                DeterministicEmbedClient(),
                InMemoryVectorRepository(),
                graph,
            )
        )
        await service.provision(tenant_id="default")
        with monkeypatch.context() as older_release:
            older_release.setattr(graph_state, "safe_citation_uri", lambda value: value)
            first = await service.release(_wiki_request(), connector)
        links = [node.attributes.get("source_uri") for node in graph.nodes.values()]
        graph.nodes.clear()

        repaired = await service.release(_wiki_request(force_reprocess=True), connector)

    assert "s3://bucket/key" in links
    assert repaired.published is True
    assert repaired.document_version_id == first.document_version_id
    assert graph.nodes
