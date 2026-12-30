"""Listing sources reads the catalog only for a caller whose scope reaches something."""

from __future__ import annotations

from dataclasses import replace

import pytest

from harborrag_core.contracts.errors import HarborCapabilityError
from harborrag_core.contracts.reader import SourceListRequest
from harborrag_core.ingestion import ReadableSource, SourceCatalogQuery
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessContext
from harborrag_core.security.context import AccessScope
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import policy, reader_access, resources

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

TENANT = TenantId("tenant-1")
ROWS = tuple(
    ReadableSource(
        source_scope_id=f"scope-{number}", connector_type="local", display_name=f"local {number}"
    )
    for number in range(3)
)
"""Three catalog rows, more than a page of two."""


class _RecordingCatalog:
    """Source catalog that answers fixed rows and records every query.

    Args:
        rows: Rows every query answers.

    Attributes:
        queries: Every query received, in order.
    """

    queries: list[SourceCatalogQuery]

    def __init__(self, rows: tuple[ReadableSource, ...]) -> None:
        self.queries = []
        self._rows = rows

    async def list_readable_sources(self, query: SourceCatalogQuery) -> tuple[ReadableSource, ...]:
        """Record ``query`` and return the fixed rows."""
        self.queries.append(query)
        return self._rows


def _service(catalog: _RecordingCatalog | None) -> RuntimeRetrievalService:
    """Return a retrieval service whose reader lists sources from ``catalog``."""
    return RuntimeRetrievalService(
        resources=replace(resources(), source_catalog=catalog), policy=policy()
    )


@pytest.mark.parametrize("scope", [None, AccessScope.nothing(TENANT)], ids=["none", "nothing"])
async def test_list_sources_without_scope_lists_nothing_and_reads_no_catalog(
    scope: AccessScope | None,
) -> None:
    """A caller whose scope reaches nothing gets an empty page before any catalog read.

    A whole-tenant caller then reaches the catalog once, so the empty page is not an
    unread catalog.

    Kills: the short-circuit removed, so a NOTHING caller's query reaches the database.
    """
    catalog = _RecordingCatalog(ROWS)
    service = _service(catalog)
    access = AccessContext(principal_id="user:usr_nobody", tenant_id=TENANT, scope=scope)

    empty = await service.list_readable_sources(SourceListRequest(access=access))
    unread = list(catalog.queries)
    control = await service.list_readable_sources(SourceListRequest(access=reader_access()))

    assert empty.sources == ()
    assert empty.has_more is False
    assert unread == []
    assert len(catalog.queries) == 1
    assert control.sources == ROWS


async def test_list_sources_reads_one_row_past_the_page() -> None:
    """The catalog is asked for one row past the page, which only tells that more follow.

    The caller's access and filters reach the catalog as they were sent.

    Kills: the catalog asked for one page only, so a further page is never reported.
    """
    catalog = _RecordingCatalog(ROWS)
    access = reader_access()
    request = SourceListRequest(
        access=access,
        source_scope_ids=("scope-0", "scope-1", "scope-2"),
        connector_types=("local",),
        after_source_scope_id="scope",
        after_labels=("prj_1", "src_1"),
        limit=2,
    )

    response = await _service(catalog).list_readable_sources(request)

    assert response.sources == ROWS[:2]
    assert response.has_more is True
    assert catalog.queries == [
        SourceCatalogQuery(
            tenant_id=str(TENANT),
            access=access,
            source_scope_ids=request.source_scope_ids,
            connector_types=request.connector_types,
            after_source_scope_id="scope",
            after_labels=("prj_1", "src_1"),
            limit=3,
        )
    ]


async def test_list_sources_without_a_catalog_names_the_missing_capability() -> None:
    """A whole-tenant listing with no catalog configured fails as a missing capability.

    Kills: the capability check dropped, which fails on the missing catalog instead.
    """
    with pytest.raises(HarborCapabilityError, match="source catalog is not configured"):
        await _service(None).list_readable_sources(SourceListRequest(access=reader_access()))
