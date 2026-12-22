"""The source scopes a tenant has published, which shared summary processing configures.

The read is system-only and takes no caller. Every case runs on a migrated SQLite file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.topology import permissions
from harborrag_core.chunking import ConnectorType
from harborrag_core.contracts import HarborConflictError
from harborrag_core.ingestion import SourceIdentity

from .ingestion_control_fixtures import advance_to_verified, candidate, make_control_plane

pytestmark = [pytest.mark.unit, pytest.mark.acl]


async def _verified(
    control: IngestionControlPlaneDatabase,
    source_scope_id: str,
    *,
    tenant_id: str = "DEFAULT",
    page: int = 1,
) -> tuple[str, str]:
    """Register one document version in the scope and verify it, without publishing it.

    The document's identity leaves the scope out, so each scope gets its own page IDs.
    """
    version = candidate(
        f"{tenant_id} {source_scope_id} {page}",
        source=SourceIdentity(
            tenant_id=tenant_id,
            connector_type=ConnectorType.CONFLUENCE,
            connection_id="wiki.example",
            source_item_id=f"{source_scope_id}-page-{page}",
            source_scope_id=source_scope_id,
        ),
    )
    await advance_to_verified(control, version)
    return str(version.document_id), str(version.document_version_id)


async def _published(
    control: IngestionControlPlaneDatabase,
    source_scope_id: str,
    *,
    tenant_id: str = "DEFAULT",
    page: int = 1,
) -> None:
    """Register, verify and publish one document version in the scope."""
    document_id, version_id = await _verified(
        control, source_scope_id, tenant_id=tenant_id, page=page
    )
    await control.publisher.publish(
        document_id=document_id, candidate_document_version_id=version_id
    )


@pytest.mark.asyncio
async def test_published_source_scope_ids_lists_every_scope_with_an_active_document(
    tmp_path: Path,
) -> None:
    """Each scope with a published document is listed once, in order.

    Kills: a list that repeats a scope for each of its documents, or is not ordered.
    """
    async with make_control_plane(tmp_path) as control:
        await _published(control, "scope-finance")
        await _published(control, "scope-engineering", page=1)
        await _published(control, "scope-engineering", page=2)

        assert await control.topology.published_source_scope_ids("DEFAULT") == (
            "scope-engineering",
            "scope-finance",
        )


@pytest.mark.asyncio
async def test_published_source_scope_ids_skips_a_scope_without_an_active_document(
    tmp_path: Path,
) -> None:
    """A scope whose only document was never published is not listed.

    Kills: the active-version condition dropped, which lists scopes of unpublished
    documents.
    """
    async with make_control_plane(tmp_path) as control:
        await _published(control, "scope-engineering")
        await _verified(control, "scope-drafts")

        assert await control.topology.published_source_scope_ids("DEFAULT") == (
            "scope-engineering",
        )


@pytest.mark.asyncio
async def test_published_source_scope_ids_never_lists_another_tenant(tmp_path: Path) -> None:
    """A scope published only in another tenant is not listed.

    Kills: the tenant condition dropped, which configures another tenant's scopes.
    """
    async with make_control_plane(tmp_path) as control:
        await _published(control, "scope-engineering")
        await _published(control, "scope-other", tenant_id="OTHER")

        assert await control.topology.published_source_scope_ids("DEFAULT") == (
            "scope-engineering",
        )
        assert await control.topology.published_source_scope_ids("OTHER") == ("scope-other",)


@pytest.mark.asyncio
async def test_published_source_scope_ids_refuses_more_scopes_than_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More published scopes than the bound fail as a conflict, not as a cut list.

    Kills: the bound dropped, or a list cut at the bound without an error.
    """
    monkeypatch.setattr(permissions, "PUBLISHED_SCOPE_LIMIT", 1)
    async with make_control_plane(tmp_path) as control:
        await _published(control, "scope-engineering")
        await _published(control, "scope-finance")

        with pytest.raises(HarborConflictError, match="exceeds"):
            await control.topology.published_source_scope_ids("DEFAULT")
