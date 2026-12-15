"""Metadata of one published document, read behind the access final check.

No transport serves it yet: the document listing that used it is closed under ACL.
"""

from __future__ import annotations

from harborrag_core.contracts.errors import HarborCapabilityError
from harborrag_core.contracts.reader import DocumentMetadata
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.retrieval.access_guards import readable_scope
from harborrag_engine.retrieval.candidate_refs import readable_snapshot

from .reader_resources import ReaderResources


class DocumentCatalogReader:
    """Describe a published document the caller may read.

    Args:
        resources: Readers shared by the bounded reader use cases.
    """

    def __init__(self, resources: ReaderResources) -> None:
        self._resources = resources

    async def metadata(
        self, document_id: str, context: StorageOperationContext
    ) -> DocumentMetadata | None:
        """Return the active metadata of a readable document, or None when it is hidden.

        A caller whose scope is missing or reaches nothing gets ``None`` before any store
        is read. A hidden document answers exactly like a missing one: both make the same
        one permission-store lookup and fail the same way when the store is down.

        Args:
            document_id: The document to describe.
            context: Storage context of the caller. Its access gives the scope the final
                check applies before and after the artifact read, and the reads run in it.

        Returns:
            The document's active metadata, or ``None`` when it is missing, outside the
            caller's scope, unpublished or changed during the read.

        Raises:
            HarborCapabilityError: The document catalog is not configured.
            HarborAuthorizationUnavailableError: The permission store could not be read
                for the final check.
        """
        resources = self._resources
        if resources.snapshots is None:
            raise HarborCapabilityError("document catalog is not configured")
        scope = readable_scope(context.access)
        if scope is None:
            return None
        snapshot = await readable_snapshot(
            resources.access,
            scope,
            document_id,
            await resources.snapshots.active_snapshot(document_id),
        )
        if (
            snapshot is None
            or snapshot.chunk_artifact is None
            or snapshot.chunk_index_artifact is None
        ):
            return None
        artifacts = await resources.chunks.get_artifacts(
            snapshot.chunk_artifact, snapshot.chunk_index_artifact, context=context
        )
        if not artifacts.entries:
            return None
        chunk = await resources.chunks.get_chunk(
            artifacts, artifacts.entries[0].chunk_id, context=context
        )
        version_id = str(snapshot.document_version_id)
        if (
            str(chunk.tenant_id) != str(context.tenant_id)
            or str(chunk.document_id) != document_id
            or str(chunk.document_version_id) != version_id
            or await readable_snapshot(resources.access, scope, document_id, snapshot) is None
        ):
            return None
        return DocumentMetadata(
            document_id=document_id,
            document_version_id=version_id,
            title=chunk.hierarchy.document_title,
            source_scope_id=chunk.source_scope_id,
            connector_type=chunk.connector_type.value,
            chunk_count=len(artifacts.entries),
        )
