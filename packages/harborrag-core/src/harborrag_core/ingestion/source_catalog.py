"""Safe reader-facing source catalog contracts.

A listed source never carries connection configuration or storage addresses.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from harborrag_core.base import StrictModel
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.security import AccessContext


class SourceEntityFacet(StrictModel):
    """One filterable fact every entity summary in a scope carries.

    Listed with the source because ``find_entities`` takes facets by name and a
    caller had no other way to learn them: the vocabulary is closed per scope,
    and a facet name the scope never declared silently matches nothing.

    Attributes:
        name: Facet name ``find_entities`` filters on.
        type: Whether the facet holds text or an integer.
        field: The connector field the value is copied from, such as a Jira custom
            field's display name or an issue attribute like ``status``, so a caller can
            map ``skill_set`` back to the field a user knows as *Skill Set*.
    """

    name: str = Field(min_length=1, max_length=64)
    type: Literal["text", "integer"] = "text"
    field: str = Field(min_length=1, max_length=256)


type EntitySummaryState = Literal["disabled", "idle", "queued", "running", "blocked", "failed"]


class ReadableSource(StrictModel):
    """One corpus scope a principal may read, without connection configuration.

    Attributes:
        source_scope_id: The source scope, which ``vector_search`` filters take.
        connector_type: Connector that ingested the scope.
        display_name: Name shown to people.
        ingestion_state: State of the scope's latest scan, when it has one.
        last_source_check_at: When the latest scan completed, or started if it has not.
        last_successful_source_check_at: When a scan last completed.
        last_successful_ingestion_at: When a listed document was last published.
        active_document_count: Published documents with these labels.
        entity_facets: Facets ``find_entities`` accepts for the scope's entities.
        entity_summaries: ``disabled`` when no summary policy covers the scope, so its
            entities have no cards and ``find_entities`` cannot reach them; otherwise the
            summary run state.
        labels: Tenant, project and source of the listed documents, the IDs access
            narrowing takes; ``None`` when the scope's documents carry none.
    """

    source_scope_id: str = Field(min_length=1, max_length=128)
    connector_type: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=256)
    ingestion_state: str | None = Field(default=None, max_length=32)
    last_source_check_at: datetime | None = None
    last_successful_source_check_at: datetime | None = None
    last_successful_ingestion_at: datetime | None = None
    active_document_count: int = Field(default=0, ge=0)
    entity_facets: tuple[SourceEntityFacet, ...] = Field(default=(), max_length=12)
    entity_summaries: EntitySummaryState | None = None
    labels: SourceLabels | None = None


class SourceCatalogQuery(StrictModel):
    """Bounded source page selector passed through the runtime port.

    Attributes:
        tenant_id: Tenant whose sources are listed.
        access: Caller whose scope bounds the listing.
        source_scope_ids: Source scopes to keep; empty keeps all.
        connector_types: Connector types to keep; empty keeps all.
        after_source_scope_id: Cursor: list the rows after this scope.
        after_labels: Cursor within that scope: the project and source label of the last
            row seen. A scope has a row per pair of labels, so without it the scope's other
            rows are passed over.
        limit: Rows to return, one more than a page to tell that more follow.
    """

    tenant_id: str = Field(min_length=1, max_length=128)
    access: AccessContext
    source_scope_ids: tuple[str, ...] = Field(default=(), max_length=20)
    connector_types: tuple[str, ...] = Field(default=(), max_length=10)
    after_source_scope_id: str | None = Field(default=None, max_length=128)
    after_labels: tuple[str, str] | None = None
    limit: int = Field(default=20, ge=1, le=21)
