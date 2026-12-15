"""Passage search and evidence reads by ID as a verified caller, each behind the access check.

The scope comes only from the caller's grants and the projects and sources the query
names. A transport passes the caller its key check verified and never a scope of its own,
so every read goes through ``check_request`` first and through the final check after.

Typical usage example:

    response = await app_service.search(access, tenant_id="acme", query=query)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.contracts.reader import (
    EvidenceReadItem,
    EvidenceReadRequest,
    EvidenceReadSelector,
    RetrievalLane,
    RetrievalRequest,
    RetrievalResponse,
)
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import NOT_FOUND_MESSAGE, Action, Narrowing
from harborrag_core.topology.search import RetrievalMode
from harborrag_engine.security.access_service import AccessRequest

if TYPE_CHECKING:
    from harborrag_core.security import AccessContext
    from harborrag_core.security.grants import CallerAccess
    from harborrag_runtime.sdk import HarborRAG


@dataclass(frozen=True, slots=True)
class SearchQuery:
    """One passage search a caller asks for.

    Attributes:
        query: Question to search for; must not be blank.
        narrowing: Projects and sources the search is limited to; empty names nothing.
        filters: The caller's evidence filters, keyed as ``RetrievalRequest.filters`` takes them.
        top_k: Passages to return, from 1 to 100.
        lane: Dense vectors, sparse terms, or both fused.
    """

    query: str
    narrowing: Narrowing
    filters: Mapping[str, object]
    top_k: int
    lane: RetrievalLane


class SearchClientMixin:
    """Search passages, and read one by ID, as a verified caller through the runtime's facades."""

    _search_runtime: Callable[[], HarborRAG]

    async def authorize(self, caller: CallerAccess, request: AccessRequest) -> AccessContext:
        """Decide what ``caller`` may read for ``request``, before any data is read.

        Every read for a verified caller starts here and filters on the returned scope.

        Args:
            caller: The caller the key check of this request verified.
            request: The action, tenant and named projects and sources.

        Returns:
            The caller, the tenant and the scope narrowed to the named items.

        Raises:
            TenantRequiredError: The caller reaches every tenant and the request names none.
            HarborNotFoundError: The tenant or a named item is unknown or outside the
                grants, with one message for every cause.
            HarborAuthError: The role is too low for the action (``forbidden`` is set).
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        return await self._search_runtime().retrieval.check_request(caller, request)

    async def search(
        self, caller: CallerAccess, *, tenant_id: str, query: SearchQuery
    ) -> RetrievalResponse:
        """Return the active passages ``caller`` may read that answer ``query``, best first.

        A caller whose scope reaches nothing gets no passage, before any embedding or
        store call. Candidates the final check drops are left out without a trace.

        Args:
            caller: The caller the key check of this request verified.
            tenant_id: Tenant the key check chose for the request.
            query: The question, its narrowing, filters, size and lane.

        Returns:
            The passages, best first, with the search's diagnostics.

        Raises:
            HarborNotFoundError: A named project or source is unknown or outside the grants.
            GraphSearchClosedError: A filter needs graph search, which is closed.
            HarborValidationError: A filter names a field that is not indexed.
            HarborNoIndexedContentError: Nothing is indexed in the tenant yet.
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        context = await self.authorize(
            caller, AccessRequest(Action.SEARCH, TenantId(tenant_id), query.narrowing)
        )
        return await self._search_runtime().retrieval.search(
            RetrievalRequest(
                access=context,
                query=query.query,
                top_k=query.top_k,
                filters=dict(query.filters),
                lane=query.lane,
                mode=RetrievalMode.FLAT,
            )
        )

    async def read_evidence(
        self, caller: CallerAccess, *, tenant_id: str, evidence_id: str
    ) -> EvidenceReadItem:
        """Return the active chunk ``evidence_id`` when ``caller`` may read it.

        The read goes through the access final check. A chunk outside the grants, in
        another tenant, of a superseded version or unknown fails alike, after the same one
        permission store lookup.

        Args:
            caller: The caller the key check of this request verified.
            tenant_id: Tenant the key check chose for the request.
            evidence_id: The chunk ID, as a search hit's ``evidence_id``; must not be blank.

        Returns:
            The available chunk, with its document version and safe citation locator.

        Raises:
            HarborNotFoundError: The chunk is unknown or ``caller`` may not read it, with one
                message for every cause.
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        context = await self.authorize(
            caller, AccessRequest(Action.READ_DOCUMENT, TenantId(tenant_id))
        )
        response = await self._search_runtime().knowledge.read_evidence(
            EvidenceReadRequest(access=context, items=(EvidenceReadSelector(chunk_id=evidence_id),))
        )
        [item] = response.items
        if item.availability != "available":
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        return item
