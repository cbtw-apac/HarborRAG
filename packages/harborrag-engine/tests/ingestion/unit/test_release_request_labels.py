"""A release request carries its run's labels and refuses another tenant's."""

from __future__ import annotations

import pytest

from harborrag_core.chunking import ConnectorType
from harborrag_core.contracts.errors import LabelGap, SourceLabelsInvalidError
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion import AdmissionSnapshot, ProcessingProfile, SourceIdentity
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_engine.ingestion.release.models import DocumentReleaseRequest, require_labels
from harborrag_engine.ingestion.release.projection import graph_write_labels

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "tenant-1"
LABELS = SourceLabels(TENANT, "prj_release", "src_release")


def _request(
    labels: SourceLabels | None, *, source_scope_id: str = "docs"
) -> DocumentReleaseRequest:
    """Return the release request of one local file of ``source_scope_id`` in ``TENANT``."""
    return DocumentReleaseRequest(
        tenant_id=TENANT,
        connector_name="local-docs",
        source=SourceRecord(id="guide.md", source_type="text/markdown", locator="guide.md"),
        source_identity=SourceIdentity(
            tenant_id=TENANT,
            connector_type=ConnectorType.LOCAL,
            connection_id="local-docs",
            source_item_id="guide.md",
            source_scope_id=source_scope_id,
        ),
        admission=AdmissionSnapshot(source_version="1"),
        processing=ProcessingProfile(
            parser_profile="parser-v1",
            normalizer_version="canonical-v1",
            chunk_strategy="chunks-v1",
            dense_encoder_profile="dense-v1",
            sparse_encoder_profile="sparse-v1",
            graph_projection_version="graph-v1",
        ),
        labels=labels,
    )


def test_require_labels_returns_the_request_labels() -> None:
    """A labelled request hands its labels on unchanged."""
    assert require_labels(_request(LABELS)) == LABELS


def test_require_labels_of_an_unlabelled_request_is_run_unlabelled() -> None:
    """A request without labels is refused with the run gap.

    Mutant killed: ``require_labels`` returns ``None`` instead of refusing, so an
    unlabelled document would reach the stores.
    """
    with pytest.raises(SourceLabelsInvalidError) as raised:
        require_labels(_request(None))

    assert raised.value.gap is LabelGap.RUN_UNLABELLED


def test_release_request_rejects_labels_of_another_tenant() -> None:
    """Labels of another tenant never ride on a release request.

    Mutant killed: the tenant check removed from ``__post_init__``, so a plan entry
    could label one tenant's document with another tenant's project and source.
    """
    with pytest.raises(ValueError, match="tenant"):
        _request(SourceLabels("tenant-2", "prj_release", "src_release"))


def test_graph_write_labels_use_the_scope_the_chunker_keys_records_with() -> None:
    """The graph writer's scope is the source scope without its surrounding spaces.

    The chunker strips the scope it stamps on every chunk, and the graph builder keys the
    document's records with that scope, so an unstripped writer scope would refuse them.

    Mutant killed: the writer scope taken unstripped from the source identity.
    """
    labels = graph_write_labels(_request(LABELS, source_scope_id=" docs "))

    assert labels == GraphWriteLabels(LABELS, "docs")
