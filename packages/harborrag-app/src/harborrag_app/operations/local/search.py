"""In-process passage search, and evidence reads by ID, as the scope's caller.

The caller comes only from the scope's access, never from the body. Over HTTP that is the
verified key, and in the CLI ``local_operator_access``. The access check, the filtered
search or read, and the final check all run in the application service.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from harborrag_app.operations.contract import OPERATIONS
from harborrag_app.operations.local.chat import filter_group
from harborrag_app.operations.schemas.evidence import EvidenceOut
from harborrag_app.operations.schemas.search import SearchHit, SearchRequest, SearchResponse
from harborrag_app.operations.scope import UNAUTHENTICATED, Scope
from harborrag_core.contracts.errors import HarborAuthError, HarborValidationError
from harborrag_core.contracts.reader import RetrievalLane
from harborrag_core.schemas.ids import ProjectId, SourceId
from harborrag_core.security.access_rules import Narrowing
from harborrag_runtime.application.chat.request_filters import retrieval_filters
from harborrag_runtime.application.search import SearchQuery

if TYPE_CHECKING:
    from harborrag_runtime.application.composition.service import AppService

CONNECTION_FILTER_REFUSED = "search narrows by project_ids and source_ids, not by connection"
"""The refusal of a ``connection`` filter, which search does not apply."""


class SearchOps:
    """The search and evidence read operations of ``LocalOperations``.

    ``LocalOperations`` sets ``_app_service``, which runs both.
    """

    _app_service: AppService

    async def search(self, scope: Scope, body: SearchRequest) -> SearchResponse:
        """Return the passages the scope's caller may read that answer the query, best first.

        Args:
            scope: Caller, grants and tenant. The access comes from the verified key over
                HTTP, or from ``local_operator_access`` in the CLI.
            body: The query, its narrowing, filters, size and lane.

        Returns:
            The passages, or none when nothing the caller may read matches.

        Raises:
            HarborAuthError: The scope has no caller access, from a verified key or the
                CLI's local operator.
            HarborValidationError: ``filters`` cannot be applied, or names a connection
                (field ``filters``).
            HarborNotFoundError: A named project or source is unknown or outside the grants.
            GraphSearchClosedError: A filter needs graph search, which is closed.
            HarborNoIndexedContentError: Nothing is indexed in the tenant yet.
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        if scope.access is None:
            raise HarborAuthError(UNAUTHENTICATED)
        scope.require(OPERATIONS["search"].role)
        response = await self._app_service.search(
            scope.access, tenant_id=scope.tenant_id, query=_search_query(body)
        )
        return SearchResponse(items=[SearchHit.from_result(result) for result in response.results])

    async def read_evidence(self, scope: Scope, evidence_id: str) -> EvidenceOut:
        """Return the passage ``evidence_id`` when the scope's caller may read it.

        Args:
            scope: Caller, grants and tenant, with the access of the verified key.
            evidence_id: A search hit's ``evidence_id``; must not be blank.

        Returns:
            The passage, its document version and a safe citation locator.

        Raises:
            HarborAuthError: The scope has no caller access, from a verified key or the
                CLI's local operator.
            HarborNotFoundError: The passage is unknown or outside the grants, with one
                message for both.
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        if scope.access is None:
            raise HarborAuthError(UNAUTHENTICATED)
        scope.require(OPERATIONS["read_evidence"].role)
        item = await self._app_service.read_evidence(
            scope.access, tenant_id=scope.tenant_id, evidence_id=evidence_id
        )
        return EvidenceOut.from_item(item)


def _search_query(body: SearchRequest) -> SearchQuery:
    """Return the application service's query for a search body.

    Args:
        body: The request body, already validated against its schema.

    Returns:
        The query with its narrowing and its evidence filters.

    Raises:
        HarborValidationError: ``filters`` cannot be applied, or names a connection.
    """
    filters = retrieval_filters(filter_group(body.filters) if body.filters is not None else None)
    if filters.connections is not None:
        raise HarborValidationError(CONNECTION_FILTER_REFUSED, {"field": "filters"})
    return SearchQuery(
        query=body.query,
        narrowing=Narrowing(
            project_ids=frozenset(ProjectId(project_id) for project_id in body.project_ids or ()),
            source_ids=frozenset(SourceId(source_id) for source_id in body.source_ids or ()),
        ),
        filters=filters.evidence,
        top_k=body.top_k,
        lane=RetrievalLane(body.lane),
    )
