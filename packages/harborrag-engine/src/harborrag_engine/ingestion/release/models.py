"""Document release request and outcome contracts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from harborrag_core.contracts.errors import LabelGap, SourceLabelsInvalidError
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion import (
    AdmissionSnapshot,
    ProcessingProfile,
    PublicationResult,
    SourceAdmissionDecision,
    SourceIdentity,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.run_contracts import RunSettings


@dataclass(frozen=True, slots=True)
class DocumentReleaseRequest:
    """One discovered document handed to the release pipeline.

    Attributes:
        tenant_id: Tenant that owns the document.
        connector_name: Connection name the run resolved.
        source: The source record the connector described.
        source_identity: Stable identity of the source item.
        admission: What the source reported about the item this run.
        processing: The run's processing identity.
        configuration_fingerprint: Fingerprint of the run's connection snapshot.
        discovery_decision: Admission decision discovery already took, if any.
        force_reprocess: Reprocess the document even when it is unchanged.
        run_settings: Settings pinned for the run, or ``None`` for the boot values.
        labels: Access labels of the document, in ``tenant_id``. ``None`` only on a run
            planned before labels existed.
    """

    tenant_id: str
    connector_name: str
    source: SourceRecord
    source_identity: SourceIdentity
    admission: AdmissionSnapshot
    processing: ProcessingProfile
    configuration_fingerprint: str | None = None
    discovery_decision: SourceAdmissionDecision | None = None
    force_reprocess: bool = False
    run_settings: RunSettings | None = None
    labels: SourceLabels | None = None

    def __post_init__(self) -> None:
        """Reject blank names or fingerprint, and a source identity or labels of another tenant."""
        if not self.tenant_id.strip() or not self.connector_name.strip():
            raise ValueError("release tenant and connector names must be non-empty")
        if (
            self.configuration_fingerprint is not None
            and not self.configuration_fingerprint.strip()
        ):
            raise ValueError("release configuration fingerprint must be non-empty")
        if self.source_identity.tenant_id != self.tenant_id:
            raise ValueError("release tenant must match its source identity tenant")
        if self.labels is not None and self.labels.tenant_id != self.tenant_id:
            raise ValueError("release labels must belong to the release tenant")


def require_labels(request: DocumentReleaseRequest) -> SourceLabels:
    """Return the labels a release request must carry.

    Args:
        request: The document's release request.

    Returns:
        The request's labels.

    Raises:
        SourceLabelsInvalidError: The request was planned without labels.
    """
    if request.labels is None:
        raise SourceLabelsInvalidError(LabelGap.RUN_UNLABELLED)
    return request.labels


class DocumentLabelReader(Protocol):
    """Reads the labels stored on documents."""

    async def document_labels(self, document_ids: Sequence[str]) -> dict[str, SourceLabels]:
        """Return the labels stored on each labelled document; unlabelled ones are left out."""
        ...


async def stored_document_labels(versions: DocumentLabelReader, document_id: str) -> SourceLabels:
    """Return the labels stored on a document, for work that has no run to carry them.

    Reindex, relation repair and topology builds write records for a document outside
    an ingestion run, so they read the labels from the document's row instead.

    Args:
        versions: Reader of the document's row.
        document_id: The document being written.

    Returns:
        The document's tenant, project and source labels.

    Raises:
        SourceLabelsInvalidError: The document's row holds no labels.
    """
    labels = (await versions.document_labels([document_id])).get(document_id)
    if labels is None:
        raise SourceLabelsInvalidError(LabelGap.DOCUMENT_UNLABELLED)
    return labels


@dataclass(frozen=True, slots=True)
class DocumentReleaseOutcome:
    """Result of releasing one document."""

    document_id: str
    document_version_id: str | None
    decision: SourceAdmissionDecision
    evidence_chunks: int = 0
    graph_nodes: int = 0
    graph_relations: int = 0
    publication: PublicationResult | None = None

    @property
    def published(self) -> bool:
        """Whether the release published a version."""
        return self.publication is not None
