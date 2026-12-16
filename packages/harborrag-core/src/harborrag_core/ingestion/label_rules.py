"""Rules that derive source labels from a connection and label each graph record.

Pure rules with no I/O. They live apart from ``labels`` because the Temporal workflow
sandbox imports ``labels``, which must stay standard-library only.

Typical usage example:

    labels = source_labels_for(connection, project)
    payload = GraphWriteLabels(labels, scope_id).for_record(
        ownership_scope=node.ownership_scope,
        source_scope_id=node.source_scope_id,
        placeholder=False,
        external=False,
    )
"""

from __future__ import annotations

from dataclasses import dataclass

from harborrag_core.contracts.errors import (
    LabelGap,
    MappingGap,
    SourceLabelsInvalidError,
    SourceMappingError,
)
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.project import Project
from harborrag_core.ingestion.labels import LABEL_TENANT_KEY, SourceLabels
from harborrag_core.ingestion.states import GraphOwnershipScope


def source_labels_for(connection: Connection, project: Project | None) -> SourceLabels:
    """Return the tenant, project and source labels of a connection's documents.

    The source label is the connection's internal ID, which is ``sources.id``.

    Args:
        connection: Connection whose documents are labelled.
        project: The connection's project as stored, or ``None`` when it was not found.

    Returns:
        The connection's tenant, its project's ID and its own ID.

    Raises:
        SourceMappingError: The project is missing, is not the connection's project, or
            belongs to another tenant.
    """
    if project is None or project.id != connection.project_id:
        raise SourceMappingError(MappingGap.PROJECT_MISSING)
    if project.tenant_id != connection.tenant_id:
        raise SourceMappingError(MappingGap.PROJECT_IN_OTHER_TENANT)
    return SourceLabels(connection.tenant_id, project.id, connection.id)


def require_tenant_labels(labels: SourceLabels, tenant_id: str) -> None:
    """Refuse labels of another tenant than the one a store writes or reads for.

    Args:
        labels: Labels of the document being written.
        tenant_id: Tenant of the store operation's context.

    Raises:
        SourceLabelsInvalidError: The labels name another tenant.
    """
    if labels.tenant_id != tenant_id:
        raise SourceLabelsInvalidError(LabelGap.DOCUMENT_MISMATCH)


@dataclass(frozen=True, slots=True)
class GraphWriteLabels:
    """The labels one graph writer stamps, applied to each record by rule GL.

    Attributes:
        labels: Labels of the document being written.
        source_scope_id: The writer's own source scope.
    """

    labels: SourceLabels
    source_scope_id: str

    def for_record(
        self,
        *,
        ownership_scope: GraphOwnershipScope,
        source_scope_id: str | None,
        placeholder: bool,
        external: bool,
    ) -> dict[str, str]:
        """Return the label properties one graph node or relation is written with.

        A tenant-owned record, an external stub and a placeholder for another scope's item
        get the tenant label only. Any other record of the writer's own scope gets all three
        labels.

        Args:
            ownership_scope: Lifecycle owner of the record.
            source_scope_id: Scope the record belongs to, ``None`` only when tenant-owned.
            placeholder: The record stands in for an item another scope has not written yet.
            external: The record is a stub that every scope linking to its item writes and
                shares, so it belongs to no single project, whatever scope it records.

        Returns:
            Label payload keys and values to store on the record.

        Raises:
            SourceLabelsInvalidError: The record belongs to another scope and is not a
                placeholder, or it is not tenant-owned and has no scope.
        """
        if ownership_scope is GraphOwnershipScope.TENANT:
            return {LABEL_TENANT_KEY: self.labels.tenant_id}
        if source_scope_id is None:
            raise SourceLabelsInvalidError(LabelGap.GRAPH_UNLABELLED)
        if external:
            return {LABEL_TENANT_KEY: self.labels.tenant_id}
        if source_scope_id == self.source_scope_id:
            return self.labels.payload()
        if placeholder:
            return {LABEL_TENANT_KEY: self.labels.tenant_id}
        raise SourceLabelsInvalidError(LabelGap.GRAPH_UNLABELLED)
