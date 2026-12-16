"""Source discovery for reader workflows, cut to the caller's access scope.

A source scope is listed once for each pair of project and source labels its published
documents carry, and only for documents the caller's scope reaches. A document without
labels is never listed, so a scope with no labelled document in scope is left out.
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import ValidationError
from sqlalchemy import Select, Subquery, and_, func, literal, select, tuple_
from sqlalchemy.engine import RowMapping

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_core.ingestion import ReadableSource, SourceCatalogQuery, SourceScanState
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.source_catalog import EntitySummaryState, SourceEntityFacet
from harborrag_core.security.context import AccessScope
from harborrag_core.summaries import SummaryFacet

from .access_scope import scope_condition
from .schema import DOCUMENT_VERSIONS, DOCUMENTS, SOURCE_SCANS
from .summary_schema import SUMMARY_SCOPES


class SourceCatalogReader:
    """List the source scopes whose published documents the caller's scope reaches.

    Each row counts, and dates, only the published documents with its labels.
    """

    _client: SQLAlchemyDBClient

    async def list_readable_sources(
        self,
        request: SourceCatalogQuery,
    ) -> tuple[ReadableSource, ...]:
        """Return one page of the source scopes the request's caller may read.

        The applied summary policy of each scope, the row the summary worker wrote the
        entity points under, declares the facets listed for it.

        Args:
            request: The tenant, caller, filters, cursor and row limit.

        Returns:
            The rows, ordered by source scope and then by project and source label.
        """
        publication = _publication(request.access.scope)
        latest_sequence = (
            select(
                SOURCE_SCANS.c.source_scope_id,
                func.max(SOURCE_SCANS.c.scan_sequence).label("scan_sequence"),
            )
            .group_by(SOURCE_SCANS.c.source_scope_id)
            .subquery("latest_source_scan")
        )
        latest = SOURCE_SCANS.alias("source_scan")
        successful = (
            select(
                SOURCE_SCANS.c.source_scope_id,
                func.max(SOURCE_SCANS.c.completed_at).label("last_successful_source_check_at"),
            )
            .where(SOURCE_SCANS.c.status == SourceScanState.COMPLETED.value)
            .group_by(SOURCE_SCANS.c.source_scope_id)
            .subquery("successful_source_scan")
        )
        summary = SUMMARY_SCOPES.alias("source_catalog_summary")
        statement = (
            select(
                publication.c.source_scope_id,
                publication.c.connector_type,
                publication.c.tenant_id,
                publication.c.project_id,
                publication.c.source_id,
                latest.c.status,
                latest.c.started_at,
                latest.c.completed_at,
                successful.c.last_successful_source_check_at,
                publication.c.last_successful_ingestion_at,
                publication.c.active_document_count,
                summary.c.policy.label("summary_policy"),
                summary.c.execution.label("summary_execution"),
            )
            .outerjoin(
                latest_sequence,
                latest_sequence.c.source_scope_id == publication.c.source_scope_id,
            )
            .outerjoin(
                summary,
                and_(
                    summary.c.tenant_id == publication.c.tenant_id,
                    summary.c.source_scope_id == publication.c.source_scope_id,
                ),
            )
            .outerjoin(
                latest,
                and_(
                    latest.c.source_scope_id == latest_sequence.c.source_scope_id,
                    latest.c.scan_sequence == latest_sequence.c.scan_sequence,
                ),
            )
            .outerjoin(successful, successful.c.source_scope_id == publication.c.source_scope_id)
            .where(publication.c.tenant_id == request.tenant_id)
        )
        statement = _filtered(statement, publication, request).order_by(
            publication.c.source_scope_id, publication.c.project_id, publication.c.source_id
        )
        async with self._client.sessions() as session:
            rows = (await session.execute(statement.limit(request.limit))).mappings().all()
        return tuple(_source_from_row(row) for row in rows)


def _publication(scope: AccessScope | None) -> Subquery:
    """Group the published documents ``scope`` reaches by source scope and labels."""
    return (
        select(
            DOCUMENTS.c.tenant_id,
            DOCUMENTS.c.source_scope_id,
            DOCUMENTS.c.project_id,
            DOCUMENTS.c.source_id,
            func.min(DOCUMENTS.c.connector_type).label("connector_type"),
            func.count(DOCUMENTS.c.document_id).label("active_document_count"),
            func.max(DOCUMENT_VERSIONS.c.activated_at).label("last_successful_ingestion_at"),
        )
        .join(
            DOCUMENT_VERSIONS,
            DOCUMENT_VERSIONS.c.document_version_id == DOCUMENTS.c.active_document_version_id,
        )
        .where(
            DOCUMENTS.c.active_document_version_id.is_not(None),
            scope_condition(scope, DOCUMENTS),
        )
        .group_by(
            DOCUMENTS.c.tenant_id,
            DOCUMENTS.c.source_scope_id,
            DOCUMENTS.c.project_id,
            DOCUMENTS.c.source_id,
        )
        .subquery("source_publication")
    )


def _filtered[RowT: tuple[object, ...]](
    statement: Select[RowT], publication: Subquery, request: SourceCatalogQuery
) -> Select[RowT]:
    """Keep the rows the request's scope, connector and cursor filters select."""
    if request.source_scope_ids:
        statement = statement.where(publication.c.source_scope_id.in_(request.source_scope_ids))
    if request.connector_types:
        statement = statement.where(publication.c.connector_type.in_(request.connector_types))
    if request.after_source_scope_id is not None and request.after_labels is None:
        statement = statement.where(publication.c.source_scope_id > request.after_source_scope_id)
    elif request.after_source_scope_id is not None and request.after_labels is not None:
        position = tuple_(
            publication.c.source_scope_id, publication.c.project_id, publication.c.source_id
        )
        statement = statement.where(
            position > tuple_(*map(literal, (request.after_source_scope_id, *request.after_labels)))
        )
    return statement


def _source_from_row(values: RowMapping) -> ReadableSource:
    source_scope_id = str(values["source_scope_id"])
    connector_type = str(values["connector_type"])
    completed_at = values["completed_at"]
    return ReadableSource(
        source_scope_id=source_scope_id,
        connector_type=connector_type,
        display_name=f"{connector_type} · {source_scope_id}",
        ingestion_state=values["status"],
        last_source_check_at=completed_at or values["started_at"],
        last_successful_source_check_at=values["last_successful_source_check_at"],
        last_successful_ingestion_at=values["last_successful_ingestion_at"],
        active_document_count=int(values["active_document_count"] or 0),
        entity_facets=_entity_facets(values["summary_policy"]),
        entity_summaries=_entity_summaries(values["summary_policy"], values["summary_execution"]),
        labels=_labels(values),
    )


def _labels(values: RowMapping) -> SourceLabels | None:
    """The row's tenant, project and source labels, or ``None`` when it has none."""
    project_id = values["project_id"]
    source_id = values["source_id"]
    if project_id is None or source_id is None:
        return None
    return SourceLabels(str(values["tenant_id"]), str(project_id), str(source_id))


def _entity_facets(policy: object) -> tuple[SourceEntityFacet, ...]:
    """The facets the applied summary policy declares, or none.

    Read through ``SummaryFacet`` so a policy persisted in an older shape still
    lists its facets; a row that does not validate lists none rather than failing
    source discovery over a summary projection.
    """
    raw = policy.get("facets") if isinstance(policy, Mapping) else None
    if not isinstance(raw, list):
        return ()
    try:
        facets = [SummaryFacet.model_validate(item) for item in raw]
    except ValidationError:
        return ()
    return tuple(
        SourceEntityFacet(name=facet.name, type=facet.kind, field=facet.field)
        for facet in facets[:12]
    )


_SUMMARY_STATES: dict[str, EntitySummaryState] = {
    "idle": "idle",
    "queued": "queued",
    "running": "running",
    "blocked": "blocked",
    "failed": "failed",
}


def _entity_summaries(policy: object, execution: object) -> EntitySummaryState | None:
    """``disabled`` without a policy, else the run state; unknown states are omitted."""
    if policy is None:
        return "disabled"
    return _SUMMARY_STATES.get(execution) if isinstance(execution, str) else None
