"""Checks and conversions between document-version rows and their domain values.

A stored document keeps its source and its labels: a candidate that disagrees with
the row is refused, never written over it. Error messages carry no stored values.
"""

from __future__ import annotations

import sqlite3

from sqlalchemy.exc import IntegrityError

from harborrag_core.contracts import HarborConflictError, HarborValidationError
from harborrag_core.contracts.errors import LabelGap, SourceLabelsInvalidError
from harborrag_core.ingestion import (
    ArtifactReference,
    ChangeFingerprints,
    DocumentIdentityBuilder,
    DocumentVersionCandidate,
    DocumentVersionSnapshot,
    DocumentVersionState,
    identity_for_source,
)
from harborrag_core.ingestion.label_rules import require_tenant_labels
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId

from .row_values import DatabaseRow, required_text

DOCUMENT_LABELS_KEY = "fk_documents_source_labels"
"""Foreign key tying a document's labels to a source of its project and tenant."""
_SQLITE_FOREIGN_KEY_FAILURE = "SQLITE_CONSTRAINT_FOREIGNKEY"


def snapshot_from_row(row: DatabaseRow) -> DocumentVersionSnapshot:
    """Rebuild a version snapshot from its ``document_versions`` row.

    Args:
        row: The version's row.

    Returns:
        The version, with every artifact reference it records.
    """

    def artifact(column: str) -> ArtifactReference | None:
        """Return the artifact reference stored in ``column``, if any."""
        value = row[column]
        return ArtifactReference.model_validate(value) if value is not None else None

    return DocumentVersionSnapshot(
        document_id=DocumentId(required_text(row, "document_id")),
        document_version_id=DocumentVersionId(required_text(row, "document_version_id")),
        fingerprints=ChangeFingerprints(
            admission_change_key=required_text(
                row,
                "admission_change_key",
            ),
            canonical_content_hash=required_text(
                row,
                "canonical_content_hash",
            ),
            retrieval_metadata_hash=required_text(
                row,
                "retrieval_metadata_hash",
            ),
            processing_fingerprint=required_text(
                row,
                "processing_fingerprint",
            ),
        ),
        state=DocumentVersionState(required_text(row, "status")),
        raw_artifact=artifact("raw_artifact"),
        raw_metadata_artifact=artifact("raw_metadata_artifact"),
        canonical_artifact=artifact("canonical_artifact"),
        chunk_artifact=artifact("chunk_artifact"),
        chunk_index_artifact=artifact("chunk_index_artifact"),
        relation_artifact=artifact("relation_artifact"),
        representation_artifact=artifact("representation_artifact"),
    )


def replay_state_from_row(row: DatabaseRow) -> DocumentVersionState:
    """Return the latest state a replay of the version can resume from.

    Args:
        row: The version's row.

    Returns:
        The state of the latest artifact the row records, or PENDING with none.
    """
    boundaries = (
        ("representation_artifact", DocumentVersionState.REPRESENTATIONS_READY),
        ("chunk_artifact", DocumentVersionState.CHUNKS_READY),
        ("canonical_artifact", DocumentVersionState.CANONICAL_READY),
        ("raw_artifact", DocumentVersionState.RAW_CAPTURED),
    )
    return next(
        (state for column, state in boundaries if row[column] is not None),
        DocumentVersionState.PENDING,
    )


def validate_candidate_identity(candidate: DocumentVersionCandidate) -> None:
    """Require the candidate's document and version IDs to be derived from its inputs.

    Args:
        candidate: The candidate being registered.

    Raises:
        HarborValidationError: An ID is not the one its source or fingerprints derive.
    """
    if identity_for_source(candidate.source_identity) != candidate.document_id:
        raise HarborValidationError("candidate document identity is not deterministic")
    expected_version = DocumentIdentityBuilder().document_version_id(
        document_id=str(candidate.document_id),
        canonical_content_hash=candidate.fingerprints.canonical_content_hash,
        retrieval_metadata_hash=candidate.fingerprints.retrieval_metadata_hash,
        processing_fingerprint=candidate.fingerprints.processing_fingerprint,
    )
    if expected_version != candidate.document_version_id:
        raise HarborValidationError("candidate document-version identity is not deterministic")


def validate_document_source(
    row: DatabaseRow,
    candidate: DocumentVersionCandidate,
) -> None:
    """Require a stored document to belong to the candidate's source item.

    Args:
        row: The document's ``documents`` row.
        candidate: The candidate being registered.

    Raises:
        HarborConflictError: The row belongs to another tenant, connection or item.
    """
    expected = (
        candidate.source_identity.tenant_id,
        candidate.source_identity.connector_type.value,
        candidate.source_identity.connection_id,
        candidate.source_identity.source_item_id,
    )
    actual = (
        row["tenant_id"],
        row["connector_type"],
        row["connection_id"],
        row["source_item_id"],
    )
    if actual != expected:
        raise HarborConflictError("document identity is bound to another source")


def new_document_labels(candidate: DocumentVersionCandidate) -> dict[str, str | None]:
    """Return the label columns a new ``documents`` row is written with.

    Args:
        candidate: The candidate whose document is registered for the first time.

    Returns:
        ``project_id`` and ``source_id``, both ``None`` for an unlabelled candidate.

    Raises:
        SourceLabelsInvalidError: The labels belong to another tenant than the source
            item (``DOCUMENT_MISMATCH``).
    """
    labels = candidate.labels
    if labels is None:
        return {"project_id": None, "source_id": None}
    require_tenant_labels(labels, candidate.source_identity.tenant_id)
    return {"project_id": labels.project_id, "source_id": labels.source_id}


def validate_document_labels(
    row: DatabaseRow, candidate: DocumentVersionCandidate
) -> dict[str, str] | None:
    """Compare a stored document's labels with the candidate's.

    Args:
        row: The document's ``documents`` row, already checked against the source item.
        candidate: The candidate being registered.

    Returns:
        The label columns to fill when the row has none and the candidate has labels,
        otherwise ``None``: the labels match, or the candidate is unlabelled.

    Raises:
        SourceLabelsInvalidError: The row holds other labels (``DOCUMENT_MISMATCH``).
    """
    labels = candidate.labels
    if labels is None:
        return None
    stored = (row["tenant_id"], row["project_id"], row["source_id"])
    if stored == (labels.tenant_id, labels.project_id, labels.source_id):
        return None
    if stored == (labels.tenant_id, None, None):
        return {"project_id": labels.project_id, "source_id": labels.source_id}
    raise SourceLabelsInvalidError(LabelGap.DOCUMENT_MISMATCH)


def refuses_document_labels(error: IntegrityError) -> bool:
    """Tell whether a failed ``documents`` write that set labels hit the labels foreign key.

    PostgreSQL counts by constraint name only, because its message echoes row values.
    SQLite names no constraint, so its foreign-key error code counts. ``documents`` has
    no other foreign key, but call this only for a write that set labels.

    Args:
        error: The error of an insert or update of a ``documents`` row.

    Returns:
        ``True`` when the labels name no source of their project and tenant.
    """
    driver_error = error.orig
    if isinstance(driver_error, sqlite3.IntegrityError):
        return driver_error.sqlite_errorname == _SQLITE_FOREIGN_KEY_FAILURE
    cause = None if driver_error is None else driver_error.__cause__
    return getattr(cause, "constraint_name", None) == DOCUMENT_LABELS_KEY


def validate_immutable_version(
    row: DatabaseRow,
    candidate: DocumentVersionCandidate,
) -> None:
    """Require a stored version to have the candidate's document and fingerprints.

    Args:
        row: The version's ``document_versions`` row.
        candidate: The candidate being registered again.

    Raises:
        HarborConflictError: The stored version differs from the candidate.
    """
    actual = (
        row["document_id"],
        row["canonical_content_hash"],
        row["retrieval_metadata_hash"],
        row["processing_fingerprint"],
    )
    expected = (
        str(candidate.document_id),
        candidate.fingerprints.canonical_content_hash,
        candidate.fingerprints.retrieval_metadata_hash,
        candidate.fingerprints.processing_fingerprint,
    )
    if actual != expected:
        raise HarborConflictError("document-version identity collision")
