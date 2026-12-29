"""Document identity lookup against a real SQLite document table."""

from __future__ import annotations

from pathlib import Path

import pytest

from harborrag_core.chunking import ConnectorType
from harborrag_core.ports.document_identity import DocumentIdentityLookup

from .ingestion_control_fixtures import (
    advance_to_verified,
    candidate,
    make_control_plane,
    source_identity,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.unit]


async def test_an_attachment_keeps_its_parent_after_the_parent_is_retired(tmp_path: Path) -> None:
    """Resolve retired parents while excluding them from active results."""
    async with make_control_plane(tmp_path) as control_plane:
        parent = candidate("parent", source=source_identity("page-1"))
        child = candidate("child", source=source_identity("attachment-1"))
        for value in (parent, child):
            await advance_to_verified(control_plane, value)
            await control_plane.publisher.publish(
                document_id=str(value.document_id),
                candidate_document_version_id=str(value.document_version_id),
            )
        await control_plane.publisher.retire_removed(document_id=str(parent.document_id))

        versions = control_plane.document_versions
        assert isinstance(versions, DocumentIdentityLookup)
        active = await versions.active_versions([str(parent.document_id), str(child.document_id)])
        assert set(active) == {str(child.document_id)}

        found = await versions.document_identities("DEFAULT", [str(child.document_id)], ["page-1"])
        assert set(found) == {str(child.document_id)}
        assert found[str(child.document_id)].source_item_to_document == {
            "page-1": str(parent.document_id)
        }


@pytest.mark.parametrize(
    "changes",
    [
        {"connection_id": "other.example", "source_scope_id": "scope-other"},
        {"connector_type": ConnectorType.JIRA},
    ],
    ids=["another-connection", "another-connector"],
)
async def test_parent_lookup_respects_source_identity(
    tmp_path: Path, changes: dict[str, str]
) -> None:
    """Exclude matching source keys from other connectors, connections and tenants."""
    async with make_control_plane(tmp_path) as control_plane:
        child = candidate("child", source=source_identity("attachment-1"))
        other = candidate(
            "other",
            source=source_identity("page-1").model_copy(update=changes),
        )
        versions = control_plane.document_versions
        for value in (child, other):
            await versions.create_candidate(value)

        found = await versions.document_identities("DEFAULT", [str(child.document_id)], ["page-1"])
        assert found[str(child.document_id)].source_item_to_document == {}
        assert await versions.document_identities("OTHER", [str(child.document_id)]) == {}
