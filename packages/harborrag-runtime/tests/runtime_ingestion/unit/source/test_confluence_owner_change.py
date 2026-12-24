"""A Confluence page whose owner changed is read again although its version did not move."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from harborrag_adapters.connectors.confluence import ConfluenceConnector, ConfluenceSpaceConfig
from harborrag_adapters.connectors.exceptions import FetchError
from harborrag_core.chunking import ConnectorType
from harborrag_core.ingestion import DocumentVersionSnapshot, SourceIdentity
from harborrag_core.ingestion.connector_contracts import ConnectorQuery
from harborrag_core.ingestion.identity import identity_for_source
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_engine.ingestion.source.models import SourceIngestionOutcome
from harborrag_runtime.ingestion import SourceIngestionService
from harborrag_runtime.ingestion.document.normalizers import (
    default_source_document_normalizer_builder,
)

from ...fixtures.release import (
    ReleaseResources,
    build_control_plane,
    build_dependencies,
    build_release_resources,
    source_request,
)

pytestmark = pytest.mark.unit

_NAMES = {
    "account-ada": "Ada Lovelace",
    "account-grace": "Grace Hopper",
    "account-ada-2": "Ada Lovelace",
}
_VERSIONS_ENDPOINT = "pages/1/versions"
_BY_ID = ConnectorQuery(filters={"content_ids": ["1"], "include_children": False})


class _OnePageCloudSite:
    """A Cloud space with one page at version 2, whose owner a test can transfer."""

    def __init__(self, owner: str) -> None:
        self.owner = owner
        self.loads = 0
        self.user_lookups_fail = False

    def get_json(self, endpoint: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Answer the v1 endpoints that Cloud still serves."""
        if endpoint == "search":
            return {"results": [{"content": self._search_result()}], "_links": {}}
        if endpoint == "user":
            if self.user_lookups_fail:
                raise FetchError("unavailable", status_code=503)
            account_id = str((params or {})["accountId"])
            return {"accountId": account_id, "displayName": _NAMES[account_id]}
        return {"accountId": "integration-account"}

    def get_json_v2(self, endpoint: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Answer the v2 endpoints, counting the version list that only a load reads."""
        del params
        if endpoint == "pages/1":
            return self._page()
        if endpoint == "spaces":
            return {"results": [{"id": "9", "key": "ENG"}]}
        if endpoint == _VERSIONS_ENDPOINT:
            self.loads += 1
            return {"results": [{"authorId": "account-ada"}]}
        return {"results": []}

    def download_bytes(self, url: str, *, max_bytes: int | None = None) -> bytes | None:
        """Refuse, because the page has no attachment."""
        raise AssertionError(f"unexpected download: {url} {max_bytes}")

    def _search_result(self) -> dict[str, Any]:
        return {
            "id": "1",
            "type": "page",
            "status": "current",
            "title": "Runbook",
            "space": {"id": 9, "key": "ENG"},
            "version": {"number": 2, "when": "2026-01-09T00:00:00.000Z"},
            "metadata": {"labels": {"results": []}},
            "history": {"ownedBy": {"accountId": self.owner, "displayName": _NAMES[self.owner]}},
            "ancestors": [],
        }

    def _page(self) -> dict[str, Any]:
        return {
            "id": "1",
            "status": "current",
            "title": "Runbook",
            "spaceId": "9",
            "authorId": "account-ada",
            "ownerId": self.owner,
            "createdAt": "2026-01-01T00:00:00.000Z",
            "version": {
                "number": 2,
                "createdAt": "2026-01-09T00:00:00.000Z",
                "authorId": "account-ada",
            },
            "body": {"storage": {"value": "<p>Restart the worker before the freeze.</p>"}},
        }


@dataclass
class _Workspace:
    """The page's site and the stores its connection is ingested into."""

    site: _OnePageCloudSite
    resources: ReleaseResources
    service: SourceIngestionService
    runs: int = 0

    async def ingest(self, query: ConnectorQuery | None = None) -> SourceIngestionOutcome:
        """Run one incremental ingestion with a connector of its own, as a worker does."""
        self.runs += 1
        return await self.service.ingest(
            replace(
                source_request(f"task-{self.runs}"),
                connector_name="wiki",
                connector_type=ConnectorType.CONFLUENCE,
                connection_id="wiki",
                source_scope_id="ENG",
                query=query or ConnectorQuery(),
            ),
            ConfluenceConnector(
                ConfluenceSpaceConfig(
                    space_key="ENG",
                    base_url="https://example.atlassian.net/wiki",
                    token="token",
                    email="me@example.com",
                ),
                client=self.site,
            ),
        )

    async def active(self) -> DocumentVersionSnapshot:
        """Return the page's published version."""
        snapshot = await self.resources.control.document_versions.active_snapshot(
            identity_for_source(
                SourceIdentity(
                    tenant_id="default",
                    connector_type=ConnectorType.CONFLUENCE,
                    connection_id="wiki",
                    source_item_id="confluence://ENG/1",
                    source_scope_id="ENG",
                )
            )
        )
        assert snapshot is not None
        return snapshot

    async def searchable_owners(self) -> set[object]:
        """Return the owners on the evidence points of the published version."""
        version = str((await self.active()).document_version_id)
        return {
            point.payload["page_owner"]
            for points in self.resources.vectors.points.values()
            for point in points.values()
            if point.payload.get("document_version_id") == version and "page_owner" in point.payload
        }


@asynccontextmanager
async def _workspace(tmp_path: Path) -> AsyncIterator[_Workspace]:
    resources = build_release_resources(build_control_plane(tmp_path))
    async with resources.control, resources.store:
        documents = DocumentReleaseService(
            replace(
                build_dependencies(resources),
                normalizer=default_source_document_normalizer_builder().build(),
            )
        )
        await documents.provision(tenant_id="default")
        yield _Workspace(
            site=_OnePageCloudSite("account-ada"),
            resources=resources,
            service=SourceIngestionService(control=resources.control, documents=documents),
        )


@pytest.mark.asyncio
async def test_an_owner_change_alone_is_published_once(tmp_path: Path) -> None:
    async with _workspace(tmp_path) as workspace:
        await workspace.ingest()
        first = await workspace.active()
        workspace.site.owner = "account-grace"

        transferred = await workspace.ingest()
        second = await workspace.active()
        owners = await workspace.searchable_owners()
        repeated = await workspace.ingest()

    assert (transferred.published, transferred.failed) == (1, 0)
    assert owners == {"Grace Hopper"}
    assert first.fingerprints.canonical_content_hash == second.fingerprints.canonical_content_hash
    assert (repeated.published, repeated.unchanged) == (0, 1)
    assert workspace.site.loads == 2


@pytest.mark.asyncio
async def test_an_owner_whose_name_lookup_fails_is_published_by_a_later_run(
    tmp_path: Path,
) -> None:
    async with _workspace(tmp_path) as workspace:
        await workspace.ingest()
        workspace.site.owner = "account-grace"
        workspace.site.user_lookups_fail = True

        interrupted = await workspace.ingest()
        kept = await workspace.searchable_owners()
        workspace.site.user_lookups_fail = False
        recovered = await workspace.ingest()
        owners = await workspace.searchable_owners()

    assert (interrupted.published, interrupted.failed) == (0, 1)
    assert kept == {"Ada Lovelace"}
    assert (recovered.published, recovered.failed) == (1, 0)
    assert owners == {"Grace Hopper"}


@pytest.mark.asyncio
async def test_a_page_transferred_back_is_published_under_its_first_version(
    tmp_path: Path,
) -> None:
    """The page's update time does not move, so the version ID of its first owner comes back."""
    async with _workspace(tmp_path) as workspace:
        await workspace.ingest()
        first = await workspace.active()
        workspace.site.owner = "account-grace"
        await workspace.ingest()
        workspace.site.owner = "account-ada"

        returned = await workspace.ingest()
        restored = await workspace.active()
        owners = await workspace.searchable_owners()
        repeated = await workspace.ingest()

    assert (returned.published, returned.failed) == (1, 0)
    assert restored.document_version_id == first.document_version_id
    assert owners == {"Ada Lovelace"}
    assert repeated.unchanged == 1
    assert workspace.site.loads == 3


@pytest.mark.asyncio
async def test_a_transfer_that_changes_no_stored_value_is_read_only_once(tmp_path: Path) -> None:
    """Two accounts can share a display name, which is all that a chunk carries."""
    async with _workspace(tmp_path) as workspace:
        await workspace.ingest()
        first = await workspace.active()
        workspace.site.owner = "account-ada-2"

        transferred = await workspace.ingest()
        repeated = await workspace.ingest()
        current = await workspace.active()

    assert (transferred.published, transferred.unchanged) == (0, 1)
    assert repeated.unchanged == 1
    assert current.document_version_id == first.document_version_id
    assert workspace.site.loads == 2


@pytest.mark.asyncio
async def test_a_page_keeps_its_key_when_runs_alternate_between_search_and_ids(
    tmp_path: Path,
) -> None:
    async with _workspace(tmp_path) as workspace:
        outcomes = [await workspace.ingest(query) for query in (None, _BY_ID, None, _BY_ID)]

    assert [outcome.published for outcome in outcomes] == [1, 0, 0, 0]
    assert workspace.site.loads == 1
