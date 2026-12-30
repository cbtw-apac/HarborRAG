"""References to immutable ingestion artifacts, and the document-version candidate.

The references are stored in workflow payloads and the control plane, so their JSON
shape stays stable. Access labels ride only on the candidate, which is never written
into an artifact.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import Field, model_validator

from harborrag_core.base import StrictModel
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId

from .labels import SourceLabels
from .source_contracts import ChangeFingerprints, SourceIdentity
from .states import DocumentVersionState


class ArtifactReference(StrictModel):
    """Reference immutable content without carrying its bytes through workflows.

    Attributes:
        bucket: Object-store bucket that holds the artifact.
        key: Object key of the artifact in ``bucket``.
        sha256: Lowercase hex SHA-256 of the artifact's bytes.
        byte_size: Size of the whole object in bytes.
        media_type: Media type of the artifact.
        byte_offset: Start of the referenced range, or ``None`` for the whole object.
        byte_length: Length of the referenced range; set together with ``byte_offset``.
    """

    bucket: str = Field(min_length=1)
    key: str = Field(min_length=1)
    sha256: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    byte_size: int = Field(ge=0)
    media_type: str = Field(min_length=1)
    byte_offset: int | None = Field(default=None, ge=0)
    byte_length: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_range(self) -> ArtifactReference:
        """Require the range's offset and length together, inside the object."""
        if (self.byte_offset is None) != (self.byte_length is None):
            raise ValueError("artifact byte_offset and byte_length must be set together")
        if self.byte_offset is None or self.byte_length is None:
            return self
        if self.byte_offset + self.byte_length > self.byte_size:
            raise ValueError("artifact byte range exceeds the artifact size")
        return self


class ContentReference(StrictModel):
    """Exact byte range for one chunk in a durable JSONL object.

    Attributes:
        bucket: Object-store bucket that holds the JSONL object.
        object_key: Object key of the JSONL object in ``bucket``.
        byte_offset: Start of the chunk's line in the object.
        byte_length: Length of the chunk's line in bytes; positive.
    """

    bucket: str = Field(min_length=1)
    object_key: str = Field(min_length=1)
    byte_offset: int = Field(ge=0)
    byte_length: int = Field(gt=0)


class RawDocumentReference(StrictModel):
    """Durable raw bytes plus the connector metadata needed for replay.

    Attributes:
        document_id: Document the raw capture belongs to.
        connector_type: Connector type that captured the bytes.
        content_hash: Lowercase hex SHA-256 of the raw content.
        source_artifact: The captured raw bytes.
        metadata_artifact: The connector metadata captured with them.
    """

    document_id: DocumentId
    connector_type: str = Field(min_length=1)
    content_hash: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    )
    source_artifact: ArtifactReference
    metadata_artifact: ArtifactReference


class ChunkIndexEntry(StrictModel):
    """Locate one canonical chunk inside an immutable JSONL artifact.

    Attributes:
        chunk_id: ID of the chunk.
        byte_offset: Start of the chunk's line in the JSONL artifact.
        byte_length: Length of the chunk's line in bytes; positive.
    """

    chunk_id: str = Field(min_length=1)
    byte_offset: int = Field(ge=0)
    byte_length: int = Field(gt=0)


class ChunkSetArtifacts(StrictModel):
    """The chunk artifacts of one document version and where each chunk sits.

    Attributes:
        chunks: The JSONL artifact holding every chunk.
        index: The artifact holding the chunk index.
        entries: Where each chunk sits in ``chunks``, in byte order.
    """

    chunks: ArtifactReference
    index: ArtifactReference
    entries: tuple[ChunkIndexEntry, ...]

    @model_validator(mode="after")
    def validate_entries(self) -> ChunkSetArtifacts:
        """Require unique chunk IDs at ordered, non-overlapping ranges inside ``chunks``."""
        chunk_ids = tuple(entry.chunk_id for entry in self.entries)
        if len(set(chunk_ids)) != len(chunk_ids):
            raise ValueError("chunk index entries must have unique chunk IDs")
        previous_end = 0
        for entry in self.entries:
            if entry.byte_offset < previous_end:
                raise ValueError("chunk index entries must be ordered and non-overlapping")
            if entry.byte_offset + entry.byte_length > self.chunks.byte_size:
                raise ValueError("chunk index entry exceeds the JSONL artifact size")
            previous_end = entry.byte_offset + entry.byte_length
        return self

    def content_reference(self, chunk_id: str) -> ContentReference:
        """Return the exact byte range of one chunk in the JSONL artifact.

        Args:
            chunk_id: ID of a chunk in ``entries``.

        Returns:
            The chunk's range in ``chunks``.

        Raises:
            KeyError: The chunk is not in the index.
        """
        entry = next(
            (candidate for candidate in self.entries if candidate.chunk_id == chunk_id),
            None,
        )
        if entry is None:
            raise KeyError(f"chunk is not present in the chunk index: {chunk_id}")
        return ContentReference(
            bucket=self.chunks.bucket,
            object_key=self.chunks.key,
            byte_offset=entry.byte_offset,
            byte_length=entry.byte_length,
        )


class DocumentVersionCandidate(StrictModel):
    """Version-addressed document candidate persisted before publication.

    Attributes:
        document_id: Document derived from ``source_identity``.
        document_version_id: Version derived from the document and its fingerprints.
        source_identity: Stable identity of the source item.
        fingerprints: Change fingerprints the version was built from.
        state: State the candidate is registered in; always PENDING when new.
        canonical_artifact: The canonical artifact, when already written.
        created_at: When the version was first seen, or ``None`` for the time of
            registration.
        labels: Access labels written on the document's row at registration, in the
            ``source_identity`` tenant. ``None`` registers the document unlabelled.
    """

    document_id: DocumentId
    document_version_id: DocumentVersionId
    source_identity: SourceIdentity
    fingerprints: ChangeFingerprints
    state: DocumentVersionState = DocumentVersionState.PENDING
    canonical_artifact: ArtifactReference | None = None
    created_at: datetime | None = None
    labels: SourceLabels | None = None
