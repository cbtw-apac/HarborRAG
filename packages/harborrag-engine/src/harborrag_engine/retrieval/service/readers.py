"""Bounded, publication-safe reader workflows for MCP clients.

Document listing, source listing and graph node resolution do not filter on the
caller's scope yet, so each is refused before any store call.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from harborrag_core.contracts.errors import ClosedUnderAclError, HarborDeadlineExceeded
from harborrag_core.contracts.reader import (
    DocumentContextRequest,
    DocumentContextResponse,
    DocumentListRequest,
    DocumentListResponse,
    EvidenceReadRequest,
    EvidenceReadResponse,
    GraphNodeResolveRequest,
    GraphNodeResolveResponse,
    SourceListRequest,
    SourceListResponse,
)
from harborrag_core.security import AccessContext
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.retrieval.access_guards import refuse_graph_search

from .document_context import DocumentContextReader
from .immutable_evidence import ImmutableEvidenceReader
from .reader_resources import ReaderResources

_READ_DEADLINE_SECONDS = 10


@asynccontextmanager
async def _read_deadline() -> AsyncIterator[None]:
    """Bound a read, reporting its end as a deadline and not as a bare ``TimeoutError``."""
    deadline = asyncio.timeout(_READ_DEADLINE_SECONDS)
    try:
        async with deadline:
            yield
    except TimeoutError as error:
        if not deadline.expired():
            raise
        raise HarborDeadlineExceeded("the read passed its deadline") from error


class ReaderRetrieval:
    """Compose the canonical reader services, each bounded by the read deadline.

    Args:
        resources: Readers shared by the bounded reader use cases.
    """

    def __init__(self, resources: ReaderResources) -> None:
        self._evidence = ImmutableEvidenceReader(resources)
        self._documents = DocumentContextReader(resources)

    async def list_documents(self, request: DocumentListRequest) -> DocumentListResponse:
        """Refuse a document listing before any store call.

        Args:
            request: The listing asked for; never read.

        Returns:
            Never returns.

        Raises:
            ClosedUnderAclError: Always, until the listing filters on the caller's scope.
        """
        raise ClosedUnderAclError()

    async def read_evidence(self, request: EvidenceReadRequest) -> EvidenceReadResponse:
        """Read authorized immutable evidence within the read deadline.

        Raises:
            HarborDeadlineExceeded: A store was too slow.
        """
        request_id = f"evidence-{uuid4().hex}"
        context = _context(request.access, request_id, "evidence-read")
        async with _read_deadline():
            items = await self._evidence.read(request, context)
        return EvidenceReadResponse(request_id, items)

    async def document_context(self, request: DocumentContextRequest) -> DocumentContextResponse:
        """Read ordered document context within the read deadline.

        Raises:
            HarborDeadlineExceeded: A store was too slow.
        """
        request_id = f"document-{uuid4().hex}"
        context = _context(request.access, request_id, "document-context")
        async with _read_deadline():
            return await self._documents.read(request, request_id, context)

    async def list_sources(self, request: SourceListRequest) -> SourceListResponse:
        """Refuse a source listing before any store call.

        Args:
            request: The listing asked for; never read.

        Returns:
            Never returns.

        Raises:
            ClosedUnderAclError: Always, until the listing filters on the caller's scope.
        """
        raise ClosedUnderAclError()

    async def resolve_graph_nodes(
        self, request: GraphNodeResolveRequest
    ) -> GraphNodeResolveResponse:
        """Refuse a graph node resolution before any store call.

        Args:
            request: The nodes asked for; never read.

        Returns:
            Never returns.

        Raises:
            GraphSearchClosedError: Always, while graph search is closed.
        """
        refuse_graph_search()


def _context(
    access: AccessContext, request_id: str, operation_kind: str
) -> StorageOperationContext:
    return StorageOperationContext.for_access(
        access, operation_kind=operation_kind, idempotency_key=request_id
    )
