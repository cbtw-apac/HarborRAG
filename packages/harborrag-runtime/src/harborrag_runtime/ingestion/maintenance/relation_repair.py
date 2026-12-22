"""Graph relation repair after source publication or reindexing.

A reverse repair re-repairs at most ``_MAX_RESOLVABLE_DECLARERS`` declarers per pass, so
one run cannot be held hostage by a tenant's whole backlog; the next run picks up where
the cursor stops.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_adapters.repositories.database.ingestion_control import UnresolvedSourceRelation
from harborrag_core.chunking import ChunkRecord
from harborrag_core.contracts.errors import SourceLabelsInvalidError, StorageNotFoundError
from harborrag_core.domain.document import Document
from harborrag_core.ingestion import (
    ActiveSourceDocument,
    ChangeFingerprintBuilder,
    ProcessingProfile,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_core.observability.log_events import FailureKind, log_event, log_failure
from harborrag_core.ports import KnowledgeGraphRepositoryPort
from harborrag_core.ports.artifacts import CanonicalDocumentArtifactPort, ChunkArtifactReaderPort
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import (
    GraphDocumentTarget,
    GraphProjectionBatch,
    GraphProjectionBuilder,
    GraphProjectionInput,
    target_connector_type,
)
from harborrag_engine.ingestion.maintenance.relation_supersession import document_relations
from harborrag_engine.ingestion.release.models import (
    DocumentReleaseRequest,
    stored_document_labels,
)

logger = logging.getLogger("harborrag.runtime.ingestion.relation_repair")


class PlannedRelease(Protocol):
    """Structural input required by relation repair after source dispatch."""

    @property
    def document_id(self) -> str:
        """Document the release published."""
        ...

    @property
    def request(self) -> DocumentReleaseRequest:
        """Request the release ran with."""
        ...


@dataclass(frozen=True, slots=True)
class RelationRepairResult:
    """Counts of one repair pass.

    Attributes:
        repaired_documents: Documents whose source relations were reconciled.
        resolved_relations: Relations that now point at a published target.
        unresolved_relations: Distinct (target, predicate) links still missing a target.
    """

    repaired_documents: int
    resolved_relations: int
    unresolved_relations: int


@dataclass(frozen=True, slots=True)
class _RepairTarget:
    """One document a repair pass reconciles.

    Attributes:
        document_id: Document to repair.
        processing_fingerprint: Fingerprint the active version must carry; ``None`` accepts
            whatever profile it was processed with, because a declarer re-repaired for a new
            target belongs to another run's configuration.
        graph_projection_version: Graph projection version the repaired edges are built with.
    """

    document_id: str
    processing_fingerprint: str | None
    graph_projection_version: str


_MAX_RESOLVABLE_DECLARERS = 10_000
_RESOLVABLE_PAGE = 500
_MAX_REINDEXED_DOCUMENTS = 100_000
_DEFAULT_REPAIR_CONCURRENCY = 8


class GraphRelationRepairService:
    """Resolve cross-document edges after a bounded source batch publishes.

    Args:
        control: Document control plane with active versions and unresolved relations.
        canonical_artifacts: Reader of canonical documents.
        chunk_reader: Reader of chunk artifacts.
        graph_store: Graph store the relations are replaced in.
        max_concurrency: Documents repaired concurrently.

    Raises:
        ValueError: ``max_concurrency`` is below one.
    """

    def __init__(
        self,
        *,
        control: IngestionControlPlaneDatabase,
        canonical_artifacts: CanonicalDocumentArtifactPort,
        chunk_reader: ChunkArtifactReaderPort,
        graph_store: KnowledgeGraphRepositoryPort,
        max_concurrency: int = _DEFAULT_REPAIR_CONCURRENCY,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("relation repair concurrency must be positive")
        self._control = control
        self._canonical = canonical_artifacts
        self._chunks = chunk_reader
        self._graph = graph_store
        self._builder = GraphProjectionBuilder()
        self._fingerprints = ChangeFingerprintBuilder()
        self._max_concurrency = max_concurrency

    async def repair(
        self,
        planned: Sequence[PlannedRelease],
        *,
        tenant_id: str,
    ) -> RelationRepairResult:
        """Repair the links of the documents a source batch just published.

        Does not prune stubs: finalization calls this once per plan page and a prune scans the
        tenant's whole graph, so ``repair_resolvable`` prunes once, after it.

        Args:
            planned: Releases of the batch.
            tenant_id: Tenant that owns the documents.

        Returns:
            Counts of what the pass repaired.
        """
        context = StorageOperationContext.system(tenant_id)
        results = await self._repair_targets(
            tuple(
                _RepairTarget(
                    document_id=item.document_id,
                    processing_fingerprint=self._fingerprints.processing_fingerprint(
                        profile=item.request.processing
                    ),
                    graph_projection_version=item.request.processing.graph_projection_version,
                )
                for item in planned
            ),
            context=context,
        )
        return self._result(results)

    async def repair_resolvable(
        self,
        *,
        tenant_id: str,
        graph_projection_version: str,
        limit: int = _MAX_RESOLVABLE_DECLARERS,
    ) -> RelationRepairResult:
        """Re-repair documents whose unresolved link targets have since been published.

        The reverse trigger. A document's links are resolved when *its* source runs, so
        a link to an item another scope ingests later stayed pointed at a stub forever.
        Every repair persists what it could not resolve; this walks the declarers whose
        targets are now active and repairs them, which re-points their links at the real
        nodes (or drops them where the far end owns the edge) and orphans the stubs.

        The declarers belong to other scopes and other runs, so one that fails to repair
        is logged and skipped rather than failing the caller's task: its unresolved rows
        stay, and a later run retries it. This is also where the stubs orphaned by this
        pass and by the caller's forward repairs are pruned, once.

        Pages by a cursor rather than "until nothing is left": a declarer whose repair
        still leaves its row (a failed or skipped repair) would otherwise loop forever.

        Args:
            tenant_id: Tenant whose declarers to repair.
            graph_projection_version: Graph projection version the repaired edges are built with.
            limit: Most declarers this pass visits.

        Returns:
            Counts of what the pass repaired; failed declarers count nothing.
        """
        context = StorageOperationContext.system(tenant_id)
        cursor = ""
        totals: list[tuple[int, int, int]] = []
        failed: list[str] = []
        visited = 0
        while visited < limit:
            page = await self._control.unresolved_relations.resolvable_declaring_documents(
                tenant_id=tenant_id,
                after=cursor,
                limit=min(_RESOLVABLE_PAGE, limit - visited),
            )
            if not page:
                break
            totals.extend(
                await self._repair_targets(
                    tuple(
                        _RepairTarget(
                            document_id=document_id,
                            processing_fingerprint=None,
                            graph_projection_version=graph_projection_version,
                        )
                        for document_id in page
                    ),
                    context=context,
                    failed=failed,
                )
            )
            visited += len(page)
            cursor = page[-1]
        if failed:
            log_event(
                logger,
                "ingestion.relation_repair_declarers_skipped",
                level=logging.WARNING,
                tenant_id=tenant_id,
                failed_count=len(failed),
                visited_count=visited,
            )
        await self._prune_stubs(context)
        return self._result(totals)

    async def _prune_stubs(self, context: StorageOperationContext) -> None:
        """Remove stubs nothing points at any more; a failure only delays the cleanup."""
        try:
            pruned = await self._graph.prune_external_stubs(context=context)
        except Exception as error:  # noqa: BLE001 -- pruning is best-effort housekeeping
            log_failure(
                logger,
                "ingestion.stub_prune_failed",
                error,
                FailureKind.EXPECTED,
                tenant_id=context.tenant_id,
            )
            return
        if pruned:
            log_event(
                logger, "ingestion.stubs_pruned", tenant_id=context.tenant_id, pruned_count=pruned
            )

    async def repair_reindexed(
        self,
        *,
        tenant_id: str,
        processing: ProcessingProfile,
        anchor_document_id: str | None,
        limit: int = _MAX_REINDEXED_DOCUMENTS,
    ) -> RelationRepairResult:
        """Restore active source edges after retired target nodes are cleaned.

        Args:
            tenant_id: Tenant whose documents to repair.
            processing: Processing profile the repaired documents' active versions carry.
            anchor_document_id: Limit the repair to this document's source scopes.
            limit: Most documents this pass repairs, from 1 to 100000.

        Returns:
            Counts of what the pass repaired.
        """
        fingerprint = self._fingerprints.processing_fingerprint(profile=processing)
        document_ids = await self._control.document_versions.active_relation_document_ids(
            tenant_id=tenant_id,
            processing_fingerprint=fingerprint,
            anchor_document_id=anchor_document_id,
            limit=limit,
        )
        context = StorageOperationContext.system(tenant_id)
        results = await self._repair_targets(
            tuple(
                _RepairTarget(
                    document_id=document_id,
                    processing_fingerprint=fingerprint,
                    graph_projection_version=processing.graph_projection_version,
                )
                for document_id in document_ids
            ),
            context=context,
        )
        await self._prune_stubs(context)
        return self._result(results)

    async def _repair_targets(
        self,
        targets: Sequence[_RepairTarget],
        *,
        context: StorageOperationContext,
        failed: list[str] | None = None,
    ) -> tuple[tuple[int, int, int], ...]:
        """Repair every target; with ``failed``, record a failing one there and go on.

        Failures are caught per target rather than with ``gather(return_exceptions=True)``,
        which would also swallow a cancelled activity's ``CancelledError``. Without
        ``failed``, the first failure cancels the other repairs and is raised as itself,
        so a retried finalization never waits behind the failed attempt's repairs.
        """

        async def repair(target: _RepairTarget) -> tuple[int, int, int]:
            try:
                return await self._repair_one(
                    target.document_id,
                    expected_processing_fingerprint=target.processing_fingerprint,
                    graph_projection_version=target.graph_projection_version,
                    context=context,
                )
            except Exception as error:
                if failed is None:
                    raise
                log_failure(
                    logger,
                    "ingestion.relation_repair_declarer_failed",
                    error,
                    FailureKind.EXPECTED,
                    tenant_id=context.tenant_id,
                    document_id=target.document_id,
                )
                failed.append(target.document_id)
                return (0, 0, 0)

        return await _run_bounded(repair, targets, limit=self._max_concurrency)

    @staticmethod
    def _result(results: Sequence[tuple[int, int, int]]) -> RelationRepairResult:
        return RelationRepairResult(
            repaired_documents=sum(result[0] for result in results),
            resolved_relations=sum(result[1] for result in results),
            unresolved_relations=sum(result[2] for result in results),
        )

    async def _repair_one(
        self,
        document_id: str,
        *,
        expected_processing_fingerprint: str | None,
        graph_projection_version: str,
        context: StorageOperationContext,
    ) -> tuple[int, int, int]:
        """Reconcile one active document's source relations with the graph.

        Skips a document whose active artifacts were cleaned: relation repair is a degradable
        follow-up and an old deployment can keep an active Postgres version after its
        disposable artifact generation is gone, so failing or retrying the whole source
        ingestion for it would be wrong. A skip is not "unresolved": nothing says any of its
        links lack a target.

        Skips a document whose row holds no labels too, because its links could only be
        written unlabelled. An unchanged document keeps such a row run after run, so failing
        here would fail every run of its connection.

        Replaces the owning version's whole link set, including an empty set. That handles
        reverse links and targets that moved after a prior repair, which reconstructing the
        initial guessed endpoints cannot name.

        Args:
            document_id: Document to repair.
            expected_processing_fingerprint: Fingerprint the active version must carry;
                ``None`` accepts any.
            graph_projection_version: Graph projection version the repaired edges are built with.
            context: Storage context of the repair's tenant.

        Returns:
            Repaired-document, resolved-relation and unresolved-link counts; the last counts
            one per distinct (target, predicate), so a link repeated on the document is still
            one missing target.

        Raises:
            RuntimeError: The active document lacks canonical graph inputs.
            ValueError: The repaired projection fails verification.
        """
        snapshot = await self._control.document_versions.active_snapshot(document_id)
        if snapshot is None:
            return (0, 0, 0)
        if (
            expected_processing_fingerprint is not None
            and snapshot.fingerprints.processing_fingerprint != expected_processing_fingerprint
        ):
            return (0, 0, 0)
        if snapshot.canonical_artifact is None or snapshot.chunk_artifact is None:
            raise RuntimeError("active document is missing canonical graph inputs")
        try:
            document, chunks = await asyncio.gather(
                self._canonical.get(
                    snapshot.canonical_artifact,
                    context=context,
                ),
                self._chunks.get_all(
                    snapshot.chunk_artifact,
                    context=context,
                ),
            )
        except StorageNotFoundError as error:
            log_failure(
                logger,
                "ingestion.relation_repair_skipped",
                error,
                FailureKind.EXPECTED,
                document_id=document_id,
                document_version_id=str(snapshot.document_version_id),
                reason="artifacts_unavailable",
            )
            return (0, 0, 0)
        source_ids = tuple(dict.fromkeys(relation.target_id for relation in document.relations))
        if not source_ids:
            await self._remember_unresolved(
                document,
                document_id,
                str(snapshot.document_version_id),
                (),
                context=context,
            )
            return (0, 0, 0)
        targets = await self._resolve_targets(document, source_ids, context=context)
        graph = self._build(
            document,
            chunks,
            resolved_targets={
                source_id: GraphDocumentTarget(
                    source_item_id=target.source_item_id,
                    document_id=target.document_id,
                    document_version_id=target.document_version_id,
                    source_scope_id=target.source_scope_id,
                    title=target.title,
                    declared_relations=frozenset(target.declared_relations),
                )
                for source_id, target in targets.items()
            },
            graph_projection_version=graph_projection_version,
        )
        relations = tuple(
            relation
            for relation in document_relations(graph)
            if relation.attributes.get("source_relation") is True
        )
        endpoint_keys = {
            node_key
            for relation in relations
            for node_key in (relation.source_node_key, relation.target_node_key)
        }
        nodes = tuple(node for node in graph.nodes if node.node_key in endpoint_keys)
        try:
            stored = await stored_document_labels(self._control.document_versions, document_id)
        except SourceLabelsInvalidError as error:
            log_failure(
                logger,
                "ingestion.relation_repair_skipped",
                error,
                FailureKind.EXPECTED,
                document_id=document_id,
                document_version_id=str(snapshot.document_version_id),
                reason="document_unlabelled",
            )
            return (0, 0, 0)
        labels = GraphWriteLabels(stored, chunks[0].source_scope_id)
        await self._graph.replace_source_relations(
            str(snapshot.document_version_id),
            nodes,
            relations,
            labels=labels,
            context=context,
        )
        verification = await self._graph.verify_projection(
            nodes,
            relations,
            context=context,
        )
        if not verification.valid:
            raise ValueError("repaired graph projection failed verification")
        await self._remember_unresolved(
            document,
            document_id,
            str(snapshot.document_version_id),
            tuple(
                UnresolvedSourceRelation(
                    target_source_item_id=unresolved.target_source_item_id,
                    target_connector_type=unresolved.target_connector_type,
                    predicate=unresolved.predicate,
                    relation_type=unresolved.relation_type,
                )
                for unresolved in graph.unresolved_relations
            ),
            context=context,
        )
        return (
            int(bool(relations)),
            len(relations),
            len(graph.unresolved_relations),
        )

    async def _remember_unresolved(
        self,
        document: Document,
        document_id: str,
        document_version_id: str,
        relations: tuple[UnresolvedSourceRelation, ...],
        *,
        context: StorageOperationContext,
    ) -> None:
        await self._control.unresolved_relations.replace_unresolved(
            tenant_id=str(context.tenant_id),
            declaring_document_id=document_id,
            declaring_document_version_id=document_version_id,
            connector_type=self._required_extra(document, "connector_type").casefold(),
            connection_id=self._required_extra(document, "connection_id"),
            relations=relations,
        )

    async def _resolve_targets(
        self,
        document: Document,
        source_item_ids: Sequence[str],
        *,
        context: StorageOperationContext,
    ) -> dict[str, ActiveSourceDocument]:
        declaring_connector = self._required_extra(document, "connector_type").casefold()
        declaring_connection = self._required_extra(document, "connection_id")
        by_connector: dict[str, list[str]] = {}
        for source_item_id in source_item_ids:
            connector = target_connector_type(declaring_connector, source_item_id).casefold()
            by_connector.setdefault(connector, []).append(source_item_id)

        async def resolve(group: tuple[str, list[str]]) -> dict[str, ActiveSourceDocument]:
            connector, ids = group
            if connector == declaring_connector:
                return await self._control.document_versions.resolve_active_sources(
                    tenant_id=context.tenant_id,
                    connector_type=connector,
                    connection_id=declaring_connection,
                    source_item_ids=ids,
                )
            return await self._control.document_versions.resolve_unambiguous_active_sources(
                tenant_id=context.tenant_id,
                connector_type=connector,
                source_item_ids=ids,
            )

        resolved = await _run_bounded(
            resolve, tuple(by_connector.items()), limit=self._max_concurrency
        )
        return {
            source_item_id: target
            for targets in resolved
            for source_item_id, target in targets.items()
        }

    def _build(
        self,
        document: Document,
        chunks: tuple[ChunkRecord, ...],
        *,
        resolved_targets: Mapping[str, GraphDocumentTarget],
        graph_projection_version: str,
    ) -> GraphProjectionBatch:
        """Build the graph projection with external stubs for unresolved targets.

        Repair is where a link is known to be unresolvable, so it is the only build that may
        stand an external stub in for the missing target.
        """
        return self._builder.build(
            GraphProjectionInput(
                document=document,
                chunks=chunks,
                resolved_targets=resolved_targets,
                graph_projection_version=graph_projection_version,
                external_stubs=True,
            )
        )

    @staticmethod
    def _required_extra(document: Document, key: str) -> str:
        value = document.provenance.extra.get(key)
        text = str(value).strip() if value is not None else ""
        if not text:
            raise ValueError(f"canonical document is missing its {key}")
        return text


async def _run_bounded[ItemT, ResultT](
    operation: Callable[[ItemT], Awaitable[ResultT]],
    items: Iterable[ItemT],
    *,
    limit: int,
) -> tuple[ResultT, ...]:
    """Run ``operation`` on every item, at most ``limit`` at once, in item order.

    The first failure cancels the other operations and is raised as itself, with its cause,
    rather than inside an ``ExceptionGroup``.
    """
    slots = asyncio.Semaphore(limit)

    async def bounded(item: ItemT) -> ResultT:
        async with slots:
            return await operation(item)

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(bounded(item)) for item in items]
    except ExceptionGroup as errors:
        first_error = errors.exceptions[0]
    else:
        return tuple(task.result() for task in tasks)
    raise first_error
