"""Source listings count only the documents the reader's scope reaches."""

from __future__ import annotations

from pathlib import Path

import pytest

from harborrag_core.ingestion import SourceCatalogQuery
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import SourceId, TenantId
from harborrag_core.security import AccessContext
from harborrag_core.security.context import AccessScope, ScopeCoverage

from .ingestion_control_fixtures import (
    advance_to_verified,
    candidate,
    make_control_plane,
    source_identity,
)

pytestmark = pytest.mark.unit

TENANT = TenantId("DEFAULT")
SCOPE = "scope-engineering"
OPEN = SourceLabels(TENANT, "project-engineering", "src_open")
HIDDEN = SourceLabels(TENANT, "project-engineering", "src_hidden")


def _access(scope: AccessScope) -> AccessContext:
    """Return the access of a reader of the tenant whose scope is ``scope``."""
    return AccessContext(principal_id="user:usr_reader", tenant_id=TENANT, scope=scope)


@pytest.mark.asyncio
async def test_list_readable_sources_counts_only_documents_in_scope(tmp_path: Path) -> None:
    """A scope holding two sources' documents counts and dates only the one in scope.

    The hidden source's document is published last, so a listing that read it would
    report its later ingestion time.
    """
    async with make_control_plane(tmp_path) as control:
        await control.source_scans.register_scope(
            source_scope_id=SCOPE,
            connector_type="confluence",
            connection_id="wiki.example",
            configuration_fingerprint="fingerprint",
        )
        for item, labels in (("page-open", OPEN), ("page-hidden", HIDDEN)):
            version = candidate(f"{item} body", source=source_identity(item), labels=labels)
            await advance_to_verified(control, version)
            await control.publisher.publish(
                document_id=str(version.document_id),
                candidate_document_version_id=str(version.document_version_id),
            )

        partial = await control.source_scans.list_readable_sources(
            SourceCatalogQuery(
                tenant_id=TENANT,
                access=_access(
                    AccessScope(
                        tenant_id=TENANT,
                        coverage=ScopeCoverage.PARTIAL,
                        source_ids=frozenset({SourceId(OPEN.source_id)}),
                    )
                ),
            )
        )
        tenant = await control.source_scans.list_readable_sources(
            SourceCatalogQuery(tenant_id=TENANT, access=_access(AccessScope.whole_tenant(TENANT)))
        )

    assert [(item.labels, item.active_document_count) for item in partial] == [(OPEN, 1)]
    assert {(item.labels, item.active_document_count) for item in tenant} == {
        (OPEN, 1),
        (HIDDEN, 1),
    }
    open_at = partial[0].last_successful_ingestion_at
    hidden_at = next(item for item in tenant if item.labels == HIDDEN).last_successful_ingestion_at
    assert open_at is not None
    assert hidden_at is not None
    assert open_at < hidden_at
