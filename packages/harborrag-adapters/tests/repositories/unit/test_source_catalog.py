"""The source catalog lists the source scopes a caller's scope reaches, with safe metadata."""

from __future__ import annotations

from pathlib import Path

import pytest

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_core.ingestion import SourceCatalogQuery
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import SourceId, TenantId
from harborrag_core.security import AccessContext
from harborrag_core.security.context import AccessScope, ScopeCoverage
from harborrag_core.summaries import SummaryFacet, SummaryPolicy

from .ingestion_control_fixtures import (
    advance_to_verified,
    candidate,
    make_control_plane,
    source_identity,
)

pytestmark = pytest.mark.unit

TENANT = TenantId("DEFAULT")


def _labels(source_key: str) -> SourceLabels:
    """Return the labels of the documents of the source ``source_key``."""
    return SourceLabels(TENANT, f"project-{source_key}", f"src_{source_key}")


def _access(scope: AccessScope) -> AccessContext:
    """Return the access of a reader of the tenant whose scope is ``scope``."""
    return AccessContext(principal_id="user:usr_reader", tenant_id=TENANT, scope=scope)


async def _publish(
    control: IngestionControlPlaneDatabase, source_scope_id: str, labels: SourceLabels
) -> None:
    """Publish one document of ``source_scope_id`` stored under ``labels``."""
    source = source_identity(f"{source_scope_id}-page").model_copy(
        update={"source_scope_id": source_scope_id}
    )
    version = candidate(f"{source_scope_id} body", source=source, labels=labels)
    await advance_to_verified(control, version)
    await control.publisher.publish(
        document_id=str(version.document_id),
        candidate_document_version_id=str(version.document_version_id),
    )


@pytest.mark.asyncio
async def test_source_catalog_lists_only_scopes_in_scope_without_connection_details(
    tmp_path: Path,
) -> None:
    """A partial scope lists its one source scope, with scan state and no connection ID."""
    async with make_control_plane(tmp_path) as control:
        for scope, connection in (("public-source", "secret-a"), ("private-source", "secret-b")):
            await control.source_scans.register_scope(
                source_scope_id=scope,
                connector_type="confluence",
                connection_id=connection,
                configuration_fingerprint="fingerprint",
            )
            scan = await control.source_scans.start(scope)
            await control.source_scans.complete(scan)
            await _publish(control, scope, _labels(scope))

        partial = await control.source_scans.list_readable_sources(
            SourceCatalogQuery(
                tenant_id=TENANT,
                access=_access(
                    AccessScope(
                        tenant_id=TENANT,
                        coverage=ScopeCoverage.PARTIAL,
                        source_ids=frozenset({SourceId(_labels("public-source").source_id)}),
                    )
                ),
            )
        )
        tenant = await control.source_scans.list_readable_sources(
            SourceCatalogQuery(tenant_id=TENANT, access=_access(AccessScope.whole_tenant(TENANT)))
        )

    assert [item.source_scope_id for item in partial] == ["public-source"]
    assert [item.source_scope_id for item in tenant] == ["private-source", "public-source"]
    assert partial[0].labels == _labels("public-source")
    assert partial[0].ingestion_state == "COMPLETED"
    assert partial[0].last_successful_source_check_at is not None
    assert "secret-a" not in partial[0].model_dump_json()


@pytest.mark.asyncio
async def test_source_catalog_lists_the_entity_facets_the_applied_summary_policy_declares(
    tmp_path: Path,
) -> None:
    """A source lists the facets its summary policy declares, or ``disabled`` without one.

    ``find_entities`` takes facets by name, and this is where a caller learns them. A scope
    with no policy gets no entity cards, so ``find_entities`` cannot reach its entities.
    """
    async with make_control_plane(tmp_path) as control:
        for scope in ("faceted-source", "plain-source"):
            await control.source_scans.register_scope(
                source_scope_id=scope,
                connector_type="jira",
                connection_id="connection",
                configuration_fingerprint="fingerprint",
            )
            await _publish(control, scope, _labels(scope))
        await control.summaries.configure(
            "DEFAULT",
            "faceted-source",
            SummaryPolicy(
                model_fingerprint="model-v1",
                facets=(
                    SummaryFacet(name="skill_set", field="Skill Set"),
                    SummaryFacet(name="years", field="Years of experience", kind="integer"),
                ),
            ),
        )
        await control.summaries.configure("DEFAULT", "plain-source", None)

        sources = await control.source_scans.list_readable_sources(
            SourceCatalogQuery(tenant_id=TENANT, access=_access(AccessScope.whole_tenant(TENANT)))
        )

    by_id = {item.source_scope_id: item for item in sources}
    faceted = by_id["faceted-source"]
    assert [(facet.name, facet.type, facet.field) for facet in faceted.entity_facets] == [
        ("skill_set", "text", "Skill Set"),
        ("years", "integer", "Years of experience"),
    ]
    assert faceted.entity_summaries == "queued"
    assert by_id["plain-source"].entity_facets == ()
    assert by_id["plain-source"].entity_summaries == "disabled"
