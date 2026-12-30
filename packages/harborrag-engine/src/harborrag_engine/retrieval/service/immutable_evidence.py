"""Indexed immutable-artifact evidence reads.

The read by ID of the evidence points carries no access filter, so every point it finds
passes the access final check before any artifact is read for it, and again before any
item is returned. The first check reads the permission store once even when no point was
found, so a hidden chunk and a missing one cost and fail alike.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from harborrag_core.chunking import ChunkRecord
from harborrag_core.contracts.errors import HarborCapabilityError, StorageNotFoundError
from harborrag_core.contracts.reader import (
    EvidenceReadItem,
    EvidenceReadRequest,
    EvidenceReadSelector,
)
from harborrag_core.domain.document_ref import DocumentRefDraft, draft_from_chunk
from harborrag_core.indexing import VectorSearchResult
from harborrag_core.ingestion import DocumentIdentityBuilder
from harborrag_core.security import AccessScope
from harborrag_core.security.citation_links import safe_citation_locator
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.retrieval.access_guards import readable_scope
from harborrag_engine.retrieval.candidate_refs import candidate_ref, kept_by_id

from .document_refs import DocumentRefResolver
from .reader_resources import ReaderResources

_CONTENT_BUDGET_BYTES = 60 * 1024
"""Text one batch returns at most. A chunk read alone is returned whole, as search returns it."""


@dataclass(frozen=True, slots=True)
class _LocatedEvidence:
    requested_index: int
    candidate: VectorSearchResult


class ImmutableEvidenceReader:
    """Use Qdrant only to locate ownership, then read canonical chunk artifacts.

    ``get_records`` reads points by ID without the caller's scope, so the access final
    check is the gate: a point outside the scope, of an unknown document or of a version
    that is not ACTIVE reads exactly like a missing one.

    Args:
        resources: Readers shared by the bounded reader use cases.
    """

    def __init__(self, resources: ReaderResources) -> None:
        self._vectors = resources.vectors
        self._access = resources.access
        self._snapshots = resources.snapshots
        self._chunks = resources.chunks
        self._storage_hosts = resources.object_store_hosts
        self._document_refs = resources.document_refs or DocumentRefResolver(None)

    async def read(
        self, request: EvidenceReadRequest, context: StorageOperationContext
    ) -> tuple[EvidenceReadItem, ...]:
        """Read the requested evidence chunks the caller is authorized to see.

        A caller whose scope is missing or reaches nothing gets every item unavailable
        before any store is read.

        Args:
            request: Chunks to read and the caller's access.
            context: Storage context of the caller; its access is the request's.

        Returns:
            One item per requested chunk, in request order.

        Raises:
            HarborCapabilityError: The immutable evidence reader is not configured.
            HarborAuthorizationUnavailableError: The permission store could not be read
                for the final check; nothing is returned.
        """
        if self._snapshots is None:
            raise HarborCapabilityError("immutable evidence reader is not configured")
        scope = readable_scope(context.access)
        if scope is None:
            return tuple(EvidenceReadItem(item.chunk_id, "unavailable") for item in request.items)
        located = await self._locate(request, context)
        accepted = await kept_by_id(
            self._access, scope, tuple(item.candidate for item in located), ref=candidate_ref
        )
        accepted_ids = {item.id for item in accepted}
        output = [EvidenceReadItem(item.chunk_id, "unavailable") for item in request.items]
        drafts: dict[int, DocumentRefDraft] = {}
        used_bytes = 0
        for item in located:
            candidate = item.candidate
            selector = request.items[item.requested_index]
            if candidate.id not in accepted_ids or not _matches_expectation(candidate, selector):
                continue
            canonical = await self._canonical_chunk(candidate, context)
            if canonical is None:
                continue
            size = len(canonical.content.encode("utf-8"))
            if len(request.items) > 1 and used_bytes + size > _CONTENT_BUDGET_BYTES:
                output[item.requested_index] = EvidenceReadItem(selector.chunk_id, "output_limit")
                continue
            used_bytes += size
            output[item.requested_index] = _available_item(canonical, self._storage_hosts)
            drafts[item.requested_index] = draft_from_chunk(
                canonical, storage_hosts=self._storage_hosts
            )

        documents = await self._document_refs.resolve(context, tuple(drafts.values()))
        for index, document in zip(drafts, documents, strict=True):
            output[index] = replace(output[index], document=document)
        await self._final_authority_check(located, output, request, scope)
        return tuple(output)

    async def _locate(
        self, request: EvidenceReadRequest, context: StorageOperationContext
    ) -> tuple[_LocatedEvidence, ...]:
        """Find the points of the requested chunks; a tenant never ingested has none."""
        identity = DocumentIdentityBuilder()
        point_ids = tuple(identity.point_id(chunk_id=item.chunk_id) for item in request.items)
        try:
            records = await self._vectors.get_records("evidence", point_ids, context=context)
        except StorageNotFoundError:
            return ()
        by_id = {record.id: record for record in records}
        output = []
        for index, selector in enumerate(request.items):
            point_id = point_ids[index]
            record = by_id.get(point_id)
            if record is None or str(record.tenant_id) != str(request.access.tenant_id):
                continue
            if str(record.payload.get("chunk_id", "")) != selector.chunk_id:
                continue
            output.append(
                _LocatedEvidence(
                    index,
                    VectorSearchResult(
                        id=record.id,
                        score=1.0,
                        raw_score=1.0,
                        payload=record.payload,
                    ),
                )
            )
        return tuple(output)

    async def _canonical_chunk(
        self, candidate: VectorSearchResult, context: StorageOperationContext
    ) -> ChunkRecord | None:
        if self._snapshots is None:
            return None
        document_id = str(candidate.payload.get("document_id", ""))
        snapshot = await self._snapshots.active_snapshot(document_id)
        if (
            snapshot is None
            or str(snapshot.document_version_id)
            != str(candidate.payload.get("document_version_id", ""))
            or snapshot.chunk_artifact is None
            or snapshot.chunk_index_artifact is None
        ):
            return None
        artifacts = await self._chunks.get_artifacts(
            snapshot.chunk_artifact, snapshot.chunk_index_artifact, context=context
        )
        chunk_id = str(candidate.payload.get("chunk_id", ""))
        try:
            chunk = await self._chunks.get_chunk(artifacts, chunk_id, context=context)
        except KeyError:
            return None
        if (
            str(chunk.tenant_id) != str(context.tenant_id)
            or str(chunk.document_id) != document_id
            or str(chunk.document_version_id) != str(snapshot.document_version_id)
        ):
            return None
        return chunk

    async def _final_authority_check(
        self,
        located: tuple[_LocatedEvidence, ...],
        output: list[EvidenceReadItem],
        request: EvidenceReadRequest,
        scope: AccessScope,
    ) -> None:
        """Make unavailable every available item the final check no longer keeps.

        It reads the permission store only when an item is available.
        """
        final = await self._access.final_check(
            scope,
            tuple(
                item.candidate
                for item in located
                if output[item.requested_index].availability == "available"
            ),
            ref=candidate_ref,
        )
        final_ids = {item.id for item in final.kept}
        for item in located:
            if (
                output[item.requested_index].availability == "available"
                and item.candidate.id not in final_ids
            ):
                output[item.requested_index] = EvidenceReadItem(
                    request.items[item.requested_index].chunk_id, "unavailable"
                )


def _available_item(chunk: ChunkRecord, storage_hosts: frozenset[str]) -> EvidenceReadItem:
    return EvidenceReadItem(
        chunk_id=str(chunk.chunk_id),
        availability="available",
        text=chunk.content,
        document_id=str(chunk.document_id),
        document_version_id=str(chunk.document_version_id),
        document_title=chunk.hierarchy.document_title,
        source_scope_id=chunk.source_scope_id,
        connector_type=chunk.connector_type.value,
        chunk_kind=tuple(kind.value for kind in chunk.chunk_kinds),
        ordinal=chunk.ordinal,
        section_path=chunk.hierarchy.section_path,
        citation_locator=safe_citation_locator(
            chunk.citation_locator.model_dump(exclude_none=True), storage_hosts=storage_hosts
        ),
    )


def _matches_expectation(candidate: VectorSearchResult, selector: EvidenceReadSelector) -> bool:
    expected_document_id = selector.expected_document_id
    expected_version_id = selector.expected_document_version_id
    return (
        expected_document_id is None
        or expected_document_id == str(candidate.payload.get("document_id", ""))
    ) and (
        expected_version_id is None
        or expected_version_id == str(candidate.payload.get("document_version_id", ""))
    )
