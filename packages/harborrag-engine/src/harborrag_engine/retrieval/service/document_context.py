"""Ordered, version-bound windows of a document's evidence chunks.

A window returns evidence records only, because route records number their ordinals
apart from evidence and would repeat them. Every chunk must belong to the caller's
tenant and the document's active version, or the window is unavailable. The access
final check passes the document's active version before anything else about the
document is reported or read, and again after the window is read. The first check reads
the permission store even for a document with no active version, so a hidden document
and a missing one cost and fail alike.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from harborrag_core.chunking import ChunkRecord, RecordKind
from harborrag_core.contracts.errors import HarborCapabilityError
from harborrag_core.contracts.reader import (
    DocumentContextChunk,
    DocumentContextOutcome,
    DocumentContextRequest,
    DocumentContextResponse,
)
from harborrag_core.domain.document_ref import DocumentRefDraft, draft_from_chunk
from harborrag_core.ingestion import ChunkSetArtifacts
from harborrag_core.security.citation_links import safe_citation_locator
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.retrieval.access_guards import readable_scope
from harborrag_engine.retrieval.candidate_refs import readable_snapshot

from .document_refs import DocumentRefResolver
from .reader_resources import ReaderResources

_CONTENT_BUDGET_BYTES = 60 * 1024


class _ContextUnavailableError(Exception):
    """The document, its anchor or one of its chunks is hidden from the caller."""


@dataclass(frozen=True, slots=True)
class _Window:
    """One page of a document context read.

    Attributes:
        chunks: Evidence chunks of the page, in document order.
        section_paths: Section path of every record the page covers, routes included.
        next_offset: Index of the record that continues the window, or ``None`` at the end.
        outcome: ``output_limit`` when the page skipped a chunk over the content budget.
        title: Document title read from the first record.
        drafts: Document reference of each returned chunk, in the same order.
    """

    chunks: tuple[DocumentContextChunk, ...]
    section_paths: tuple[tuple[str, ...], ...]
    next_offset: int | None
    outcome: DocumentContextOutcome
    title: str | None
    drafts: tuple[DocumentRefDraft, ...] = ()


class DocumentContextReader:
    """Read ordered windows of evidence chunks from a document's active version.

    Route records are never returned, but their section paths still reach the outline.

    Args:
        resources: Readers shared by the bounded reader use cases.
    """

    def __init__(self, resources: ReaderResources) -> None:
        self._access = resources.access
        self._snapshots = resources.snapshots
        self._chunks = resources.chunks
        self._storage_hosts = resources.object_store_hosts
        self._document_refs = resources.document_refs or DocumentRefResolver(None)

    async def read(
        self,
        request: DocumentContextRequest,
        request_id: str,
        context: StorageOperationContext,
    ) -> DocumentContextResponse:
        """Return the requested chunk window, or an unavailable response when it is hidden.

        A caller whose scope is missing or reaches nothing gets ``unavailable`` before any
        store is read. A document outside the scope, unknown to the permission store or
        without an ACTIVE version is ``unavailable`` exactly like a missing one, and is
        never reported as ``version_changed``.

        Args:
            request: Document, anchor and window to read.
            request_id: Identifies this read in the response and in logs.
            context: Storage context of the caller; its access is the request's.

        Returns:
            The chunk window and its outcome.

        Raises:
            HarborCapabilityError: The document context reader is not configured.
            HarborAuthorizationUnavailableError: The permission store could not be read
                for the final check; nothing is returned.
        """
        if self._snapshots is None:
            raise HarborCapabilityError("document context reader is not configured")
        unavailable = DocumentContextResponse(request_id, "unavailable", request.document_id)
        scope = readable_scope(context.access)
        if scope is None:
            return unavailable
        snapshot = await readable_snapshot(
            self._access,
            scope,
            request.document_id,
            await self._snapshots.active_snapshot(request.document_id),
        )
        if (
            snapshot is None
            or snapshot.chunk_artifact is None
            or snapshot.chunk_index_artifact is None
        ):
            return unavailable
        version_id = str(snapshot.document_version_id)
        if (
            request.expected_document_version_id is not None
            and request.expected_document_version_id != version_id
        ):
            return DocumentContextResponse(
                request_id, "version_changed", request.document_id, version_id
            )
        artifacts = await self._chunks.get_artifacts(
            snapshot.chunk_artifact,
            snapshot.chunk_index_artifact,
            context=context,
        )
        try:
            start = await self._start(request, artifacts, version_id, context)
            window = await self._window(request, artifacts, version_id, start, context)
        except _ContextUnavailableError:
            return unavailable
        chunks = await self._with_documents(window, context)
        if await readable_snapshot(self._access, scope, request.document_id, snapshot) is None:
            return unavailable
        outline = (
            tuple(dict.fromkeys(path for path in window.section_paths if path))
            if request.include_outline
            else ()
        )
        return DocumentContextResponse(
            request_id,
            window.outcome,
            request.document_id,
            version_id,
            chunks,
            outline,
            window.next_offset,
            window.title,
        )

    async def _with_documents(
        self, window: _Window, context: StorageOperationContext
    ) -> tuple[DocumentContextChunk, ...]:
        """Attach each chunk's document, with at most one lookup for the window."""
        documents = await self._document_refs.resolve(context, window.drafts)
        return tuple(
            replace(chunk, document=document)
            for chunk, document in zip(window.chunks, documents, strict=True)
        )

    async def _window(
        self,
        request: DocumentContextRequest,
        artifacts: ChunkSetArtifacts,
        version_id: str,
        start: int,
        context: StorageOperationContext,
    ) -> _Window:
        """Read one page of evidence chunks, starting at record ``start``.

        The page reads on to the next evidence record before it ends, so it returns an
        offset only when more evidence follows. The offset points just after the last
        returned chunk, which leaves the routes in front of the next chunk to the next
        page. Every chunk of a version carries the same ``document_title``, so the first
        record supplies it.
        """
        chunks: list[DocumentContextChunk] = []
        drafts: list[DocumentRefDraft] = []
        section_paths: list[tuple[str, ...]] = []
        used_bytes = 0
        after_last_chunk = start
        title: str | None = None
        for index, entry in enumerate(artifacts.entries[start:], start=start):
            chunk = await self._chunks.get_chunk(artifacts, entry.chunk_id, context=context)
            self._validate_chunk(chunk, request, version_id, context)
            if title is None:
                title = chunk.hierarchy.document_title
            section_paths.append(chunk.hierarchy.section_path)
            if chunk.record_kind != RecordKind.EVIDENCE:
                continue
            size = len(chunk.content.encode("utf-8"))
            if not chunks and size > _CONTENT_BUDGET_BYTES:
                return _Window((), tuple(section_paths), index + 1, "output_limit", title)
            if len(chunks) >= request.limit or used_bytes + size > _CONTENT_BUDGET_BYTES:
                covered = tuple(section_paths[: after_last_chunk - start])
                return _Window(tuple(chunks), covered, after_last_chunk, "ok", title, tuple(drafts))
            used_bytes += size
            chunks.append(_context_chunk(chunk, self._storage_hosts))
            drafts.append(draft_from_chunk(chunk, storage_hosts=self._storage_hosts))
            after_last_chunk = index + 1
        return _Window(tuple(chunks), tuple(section_paths), None, "ok", title, tuple(drafts))

    async def _start(
        self,
        request: DocumentContextRequest,
        artifacts: ChunkSetArtifacts,
        version_id: str,
        context: StorageOperationContext,
    ) -> int:
        """Return the index of the record the window starts from."""
        if request.offset:
            return min(request.offset, len(artifacts.entries))
        if request.anchor_chunk_id is not None:
            result = next(
                (
                    index
                    for index, entry in enumerate(artifacts.entries)
                    if entry.chunk_id == request.anchor_chunk_id
                ),
                None,
            )
            if result is None:
                raise _ContextUnavailableError
            return result
        if request.anchor_section_path:
            for index, entry in enumerate(artifacts.entries):
                chunk = await self._chunks.get_chunk(artifacts, entry.chunk_id, context=context)
                self._validate_chunk(chunk, request, version_id, context)
                if chunk.hierarchy.section_path == request.anchor_section_path:
                    return index
            raise _ContextUnavailableError
        return 0

    @staticmethod
    def _validate_chunk(
        chunk: ChunkRecord,
        request: DocumentContextRequest,
        version_id: str,
        context: StorageOperationContext,
    ) -> None:
        """Hide the window when a chunk belongs to another tenant, document or version."""
        if (
            str(chunk.tenant_id) != str(context.tenant_id)
            or str(chunk.document_id) != request.document_id
            or str(chunk.document_version_id) != version_id
        ):
            raise _ContextUnavailableError


def _context_chunk(chunk: ChunkRecord, storage_hosts: frozenset[str]) -> DocumentContextChunk:
    return DocumentContextChunk(
        chunk_id=str(chunk.chunk_id),
        ordinal=chunk.ordinal,
        record_kind=chunk.record_kind,
        text=chunk.content,
        chunk_kind=tuple(kind.value for kind in chunk.chunk_kinds),
        section_path=chunk.hierarchy.section_path,
        citation_locator=safe_citation_locator(
            chunk.citation_locator.model_dump(exclude_none=True), storage_hosts=storage_hosts
        ),
    )
