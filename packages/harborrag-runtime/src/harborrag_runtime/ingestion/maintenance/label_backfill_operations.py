"""Compose the stores and run the label backfill of one tenant.

Only the Qdrant and FalkorDB providers can label in place. A tenant with no ``tenants``
row is refused before any store is provisioned or read, and no mode creates an evidence
collection. Every store opened here is closed when the run ends, whether it
passed or failed. Progress carries IDs and counts only.

Typical usage example:

    report = await run_label_backfill(settings, LabelBackfillRequest("tenant-1", mode))
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from harborrag_adapters.repositories.errors import HarborStorageValidationError
from harborrag_core.contracts.errors import (
    HarborCapabilityError,
    HarborConfigurationError,
    HarborNotFoundError,
)
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import VectorProjectionPolicy, VectorProjectionStore
from harborrag_engine.ingestion.maintenance import (
    BackfillMode,
    LabelBackfillReport,
    LabelBackfillRequest,
    PageProgress,
    SourceLabelBackfill,
)
from harborrag_engine.ingestion.projections.vector import EVIDENCE_INDEX
from harborrag_runtime.composition.resources import (
    build_ingestion_control,
    build_knowledge_graph,
    build_vector_repository,
    connect_all,
    evidence_dimension,
)

if TYPE_CHECKING:
    from harborrag_core.ports.labels import GraphLabelPort, VectorPayloadMaintenancePort
    from harborrag_core.ports.storage import VectorRepositoryPort
    from harborrag_runtime.config.settings import RuntimeSettings

_SUPPORTED_VECTOR_PROVIDER = "qdrant"
_SUPPORTED_GRAPH_PROVIDER = "falkordb"


async def run_label_backfill(
    settings: RuntimeSettings,
    request: LabelBackfillRequest,
    *,
    on_page: Callable[[PageProgress], None] | None = None,
) -> LabelBackfillReport:
    """Count, label or verify one tenant's evidence points and graph records.

    The tenant must have a ``tenants`` row. APPLY and VERIFY then give its evidence
    collection the label indexes, and a dry run provisions nothing. No mode creates a
    collection: for a tenant without one each raises ``StorageNotFoundError``.

    The provider check makes the vector store Qdrant and the graph FalkorDB, which
    implement the payload and graph label ports. The composition types cannot show that,
    so both stores are cast to those ports.

    Args:
        settings: Runtime settings that name the stores.
        request: Tenant, mode, sources, page size and resume cursor.
        on_page: Called after every page, also during APPLY's closing verify pass.

    Returns:
        The report; it has not passed when it lists any gap.

    Raises:
        HarborCapabilityError: The vector store is not Qdrant or the graph is not FalkorDB.
        HarborConfigurationError: The embedding settings do not match the collection.
        HarborNotFoundError: The tenant has no ``tenants`` row. Nothing was provisioned or
            read.
    """
    _require_supported_providers(settings)
    control = build_ingestion_control(settings)
    vectors = build_vector_repository(settings)
    graph = build_knowledge_graph(settings)
    await connect_all((control, vectors, graph))
    try:
        if not await control.label_reader.tenant_exists(request.tenant_id):
            raise HarborNotFoundError(f"tenant {request.tenant_id} not found")
        await _provision(settings, vectors, request)
        return await SourceLabelBackfill(
            documents=control.label_reader,
            vectors=cast("VectorPayloadMaintenancePort", vectors),
            graph=cast("GraphLabelPort", graph),
            on_page=on_page,
        ).run(request)
    finally:
        await asyncio.gather(
            control.close(), vectors.close(), graph.close(), return_exceptions=True
        )


async def _provision(
    settings: RuntimeSettings, vectors: VectorRepositoryPort, request: LabelBackfillRequest
) -> None:
    """Give an existing evidence collection its label indexes, but never create one.

    An empty collection would hide that the tenant's points were lost, or leave a stray one
    for a tenant that was never ingested. A dry run changes nothing.

    Raises:
        HarborConfigurationError: The embedding settings do not match the collection.
    """
    context = StorageOperationContext.system(request.tenant_id)
    if request.mode is BackfillMode.DRY_RUN:
        return
    if not await vectors.index_exists(EVIDENCE_INDEX, context=context):
        return
    dimension = evidence_dimension(settings)
    try:
        await VectorProjectionStore(vectors, VectorProjectionPolicy(dimension=dimension)).provision(
            context=context
        )
    except HarborStorageValidationError as error:
        existing = error.context.metadata.get("existing_dimension")
        if existing is None or existing == dimension:
            raise
        raise HarborConfigurationError(
            f"the evidence collection has {existing} dimensions, but this command's embedding "
            f"settings give {dimension}; run it with the workers' HARBORRAG_EMBEDDING_* settings"
        ) from error


def _require_supported_providers(settings: RuntimeSettings) -> None:
    """Refuse a vector or graph provider the backfill cannot label in place."""
    if (
        settings.vector_provider != _SUPPORTED_VECTOR_PROVIDER
        or settings.graph_provider != _SUPPORTED_GRAPH_PROVIDER
    ):
        raise HarborCapabilityError(
            f"label backfill supports only the {_SUPPORTED_VECTOR_PROVIDER} vector store "
            f"and the {_SUPPORTED_GRAPH_PROVIDER} graph"
        )
