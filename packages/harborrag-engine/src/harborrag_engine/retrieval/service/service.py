"""Authoritative retrieval service implementation.

Every search candidate passes the access final check twice: in the widening loop, and
again after its evidence is loaded and before any rerank, evidence selection or result.
Reads by ID pass the same check, through the readers' shared ``access``.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import replace
from time import perf_counter
from types import MappingProxyType
from typing import TYPE_CHECKING
from uuid import uuid4

from harborrag_core.contracts.errors import StorageNotFoundError
from harborrag_core.contracts.reader import (
    EntityFindRequest,
    EntityFindResponse,
)
from harborrag_core.domain.document_ref import draft_from_payload
from harborrag_core.indexing import VectorFilter, VectorSearchResult
from harborrag_core.observability.log_events import log_event
from harborrag_core.ports.document_identity import DocumentIdentityLookup
from harborrag_core.security import AccessContext
from harborrag_core.storage import StorageOperationContext
from harborrag_core.topology.search import RetrievalMode
from harborrag_engine.ingestion.projections.vector import EVIDENCE_INDEX
from harborrag_engine.retrieval import (
    ActiveVersionCandidateValidator,
    AuthoritativeGraphSearch,
    AuthoritativeProjectionSearch,
    AuthoritativeSearchDiagnostics,
    AuthoritativeSearchRequest,
    AuthoritativeSearchResult,
    RetrievalLane,
)
from harborrag_engine.retrieval.access_guards import readable_scope, refuse_graph_search
from harborrag_engine.retrieval.candidate_refs import candidate_ref, public_drop_counts
from harborrag_engine.retrieval.duplicates import collapse_duplicates, duplicate_identity
from harborrag_engine.retrieval.evidence_filters import (
    FACET_FILTER_PREFIX,
    validate_evidence_filter,
)
from harborrag_engine.retrieval.service.contracts import (
    CloseOperation,
    RetrievalDiagnostics,
    RetrievalOptions,
    RetrievalPolicy,
    RetrievalResources,
    RetrievalStep,
    RetrievalTelemetry,
    RuntimeRetrievalReport,
)
from harborrag_engine.retrieval.service.document_refs import DocumentRefResolver
from harborrag_engine.retrieval.service.errors import no_indexed_content
from harborrag_engine.retrieval.service.evidence import (
    budget_diagnostics,
    build_evidence_bundle,
    select_evidence,
)
from harborrag_engine.retrieval.service.graph_observation import GraphObservation, GraphObserver
from harborrag_engine.retrieval.service.graph_service import RuntimeGraphRetrievalMixin
from harborrag_engine.retrieval.service.reader_service import RuntimeReaderRetrievalMixin
from harborrag_engine.retrieval.service.readers import ReaderResources, ReaderRetrieval
from harborrag_engine.retrieval.service.reranking import PassageReranker
from harborrag_engine.retrieval.service.result_loader import EvidenceResultLoader
from harborrag_engine.retrieval.service.source_fields import SourceFieldTrace, split_field_filters
from harborrag_engine.retrieval.service.topology import TopologyRetrieval
from harborrag_engine.retrieval.service.validation import validate_retrieval_request
from harborrag_engine.security import AccessService, DropReason, note_final_check
from harborrag_engine.security.decision import TELEMETRY_FAILED_EVENT

RERANK_POOL_FACTOR = 4
RERANK_POOL_LIMIT = 100
_DROP_COUNT_RECORDING = "final_check_drops"
"""What a failed drop count was recording, as its ``access.telemetry_failed`` log names it."""

_NO_CANDIDATES = AuthoritativeSearchDiagnostics(
    candidate_count=0,
    accepted_count=0,
    stale_count=0,
    unpublished_count=0,
    malformed_count=0,
    search_window=0,
    exhausted=True,
)

logger = logging.getLogger("harborrag.engine.retrieval.service.service")

if TYPE_CHECKING:
    from collections.abc import Sequence

    from harborrag_core.domain.retrieval import RetrievalResult
    from harborrag_core.ports.storage import VectorRepositoryPort


class _NullRetrievalTelemetry:
    """Retrieval telemetry that records nothing."""

    def record_final_check_drops(self, dropped: Mapping[DropReason, int]) -> None:
        """Drop the counts."""
        del dropped

    def retrieval_step(self, step: RetrievalStep) -> AbstractContextManager[object]:
        """Return a context that traces nothing."""
        del step
        return nullcontext()


class RuntimeRetrievalService(RuntimeGraphRetrievalMixin, RuntimeReaderRetrievalMixin):
    """Search evidence within the caller's scope and keep what the access final check passes.

    Args:
        resources: Stores and model clients the service reads through.
        policy: Process-wide retrieval settings.
        close_resources: Close operations ``aclose`` runs, in reverse order.
        telemetry: Metrics sink for final-check drops and step traces; ``None`` drops them.
    """

    def __init__(
        self,
        *,
        resources: RetrievalResources,
        policy: RetrievalPolicy,
        close_resources: tuple[CloseOperation, ...] = (),
        telemetry: RetrievalTelemetry | None = None,
    ) -> None:
        self._sparse = resources.sparse_encoder
        self._graph = resources.graph_repository
        self._policy = policy
        self._result_loader = EvidenceResultLoader(resources.embed_client, policy)
        self._reranker = (
            PassageReranker(resources.rerank_client)
            if resources.rerank_client is not None
            else None
        )
        self._candidate_validator = ActiveVersionCandidateValidator(resources.active_versions)
        self._vector_repository = resources.vector_repository
        self._document_refs = DocumentRefResolver(
            resources.document_snapshots
            if isinstance(resources.document_snapshots, DocumentIdentityLookup)
            else None,
            resources.access,
        )
        self._reader = ReaderRetrieval(
            ReaderResources(
                vectors=resources.vector_repository,
                access=resources.access,
                topology=resources.topology_repository,
                snapshots=resources.document_snapshots,
                chunks=resources.chunk_reader,
                sources=resources.source_catalog,
                graph=resources.graph_repository,
                summaries=resources.summary_repository,
                object_store_hosts=policy.object_store_hosts,
                document_refs=self._document_refs,
            )
        )
        self._topology = TopologyRetrieval(
            resources.topology_repository,
            resources.vector_repository,
            self._candidate_validator,
            policy=policy.topology.model_copy(update={"semantic_weight": policy.semantic_weight}),
            contextual=resources.contextual_search,
        )
        self._access = resources.access
        self._search = AuthoritativeProjectionSearch(
            resources.vector_repository,
            resources.access,
            over_fetch_factor=policy.over_fetch_factor,
        )
        self._fields = SourceFieldTrace(resources.vector_repository, EVIDENCE_INDEX)
        self._graph_search = (
            AuthoritativeGraphSearch(
                resources.graph_repository,
                resources.active_versions,
                resources.topology_repository,
            )
            if resources.graph_repository is not None
            else None
        )
        self._close_resources = close_resources
        self._telemetry = telemetry or _NullRetrievalTelemetry()
        self._observer = (
            GraphObserver(resources.graph_repository)
            if resources.graph_repository is not None and resources.topology_repository is None
            else None
        )
        self._closed = False

    async def find_entities(self, request: EntityFindRequest) -> EntityFindResponse:
        """Refuse an entity search before any embedding or store call.

        The entity index is a graph surface, and graph reads do not carry the
        caller's scope yet.

        Args:
            request: The entity search; never read.

        Returns:
            Never returns.

        Raises:
            GraphSearchClosedError: Always, while graph search is closed.
        """
        refuse_graph_search()

    @property
    def vector_repository(self) -> VectorRepositoryPort:
        """The connected vector client, so the memory index shares it instead of opening a second one.

        Memory lives in its own logical collection, never the document or evidence one.
        """
        return self._vector_repository

    @property
    def embedding_dimensions(self) -> int:
        """Dense vector width, so a second index matches this deployment."""
        return self._policy.embedding_dimensions

    @property
    def access_service(self) -> AccessService:
        """The access service whose final check guards every search of this service."""
        return self._access

    async def retrieve(
        self,
        query: str,
        *,
        tenant_id: str,
        top_k: int = 10,
        options: RetrievalOptions | None = None,
        access: AccessContext,
    ) -> RuntimeRetrievalReport:
        """Search active evidence vectors within the caller's scope and return their content.

        Every vector read carries ``access.scope``. A caller whose scope is missing
        or reaches nothing gets the empty report before any embedding or store call.
        Graph lanes do not carry a scope yet, so a graph mode, graph observation or
        a ``facet.*`` filter is refused before any read, and the entity lane is off.
        Candidates pass the access final check in the search and again once loaded.
        Its drops are recorded once per search, and out-of-scope ones never reach the
        diagnostics. The same drops, with the candidates kept after loading, are added
        to the open access decision scope.

        Filters are split before searching. The caller's own keys are checked
        before permission conditions join them, and an unindexed key is refused
        rather than scanned. A ``fields.*`` filter names an item's own fields, such
        as a Jira issue's custom fields, which its attachments do not carry. It is
        resolved to the matching items first and applied as their evidence or
        evidence attached to them, so an attached document is reached through the
        issue it belongs to. When no item has those values nothing can qualify, and
        an empty membership condition is not one every backend accepts, so the
        search is skipped.

        Args:
            query: Question to search for; must not be blank.
            tenant_id: Tenant searched; must be ``access``'s tenant.
            top_k: Passages to return, from 1 to 100.
            options: Lane, filters and reranking; the defaults search hybrid and flat.
            access: The caller, whose scope bounds every read.

        Returns:
            The passages, best first, with the search's diagnostics.

        Raises:
            GraphSearchClosedError: ``options`` ask for a graph mode, graph
                observation or a ``facet.*`` filter.
            HarborNoIndexedContentError: The tenant has no evidence index.
            HarborAuthorizationUnavailableError: The permission store could not be
                read for the final check; nothing is returned.
        """
        validate_retrieval_request(query, top_k)
        selected = options or RetrievalOptions()
        validate_evidence_filter(selected.filters)
        started = perf_counter()
        request_id = f"retrieval-{uuid4().hex}"
        context = self._retrieval_context(
            request_id=request_id,
            tenant_id=tenant_id,
            access=access,
        )
        if _asks_for_graph(selected):
            refuse_graph_search()
        scope = readable_scope(access)
        if scope is None:
            logger.info(
                "Retrieval skipped: the caller's scope reaches nothing",
                extra={"request_id": request_id},
            )
            return _empty_report(request_id, selected.lane, top_k)
        reranker = self._requested_reranker(selected, request_id)
        pool = rerank_pool(top_k) if reranker is not None else top_k
        step = self._telemetry.retrieval_step
        with step(RetrievalStep.SPARSE_ENCODE):
            sparse_vector = (
                self._sparse.encode_query(query).vector
                if selected.lane in {RetrievalLane.SPARSE, RetrievalLane.HYBRID}
                else None
            )
        with step(RetrievalStep.DENSE_EMBED):
            dense_vector = (
                await self._result_loader.dense_vector(query)
                if selected.lane in {RetrievalLane.DENSE, RetrievalLane.HYBRID}
                else None
            )
        field_filter, chunk_filter = split_field_filters(selected.filters)
        traced: tuple[str, ...] | None = None
        missing_index: StorageNotFoundError | None = None
        with step(RetrievalStep.VECTOR_QUERY):
            try:
                if field_filter is not None:
                    traced = await self._fields.matching_items(
                        field_filter, access=scope, context=context
                    )
                    chunk_filter = SourceFieldTrace.scope(traced, chunk_filter)
                    selected = replace(selected, filters=chunk_filter)
                search = (
                    await self._search.search(
                        AuthoritativeSearchRequest(
                            lane=selected.lane,
                            top_k=pool,
                            dense_vector=dense_vector,
                            sparse_vector=sparse_vector,
                            filters=chunk_filter,
                            dense_weight=self._policy.dense_weight,
                        ),
                        access=scope,
                        context=context,
                    )
                    if traced != ()
                    else AuthoritativeSearchResult((), _NO_CANDIDATES, drops={})
                )
            except StorageNotFoundError as exc:
                missing_index = exc
        if missing_index is not None:
            logger.info(
                "Retrieval found no index for the tenant",
                extra={"request_id": request_id, "tenant_id": tenant_id},
            )
            raise no_indexed_content() from missing_index
        with step(RetrievalStep.GRAPH_EXPAND):
            topology = await self._topology.prepare(
                query,
                search.candidates,
                options=selected,
                context=context,
                dense_vector=dense_vector,
            )
        with step(RetrievalStep.EVIDENCE_LOAD):
            loaded, load_failures = await self._result_loader.load_candidates(
                topology.candidates,
                request_id=request_id,
            )
        with step(RetrievalStep.GRAPH_EXPAND):
            observation = (
                await self._observer.observe(
                    search.candidates,
                    context=context,
                    request_id=request_id,
                    memory_seeds=selected.graph_seeds,
                )
                if selected.observe_graph and self._observer is not None
                else GraphObservation()
            )
        with step(RetrievalStep.ASSEMBLY):
            # Resolve before the access final check. A slow identity lookup can overlap a
            # revocation or a new publication.
            loaded = await self._attach_documents(context, loaded)
            loaded, topology_diagnostics = await self._topology.finalize(
                topology, loaded, context=context
            )
            loaded_check = await self._access.final_check(
                scope, tuple(candidate for candidate, _ in loaded), ref=candidate_ref
            )
            drops = _request_drops(search.drops, loaded_check.dropped)
            note_final_check(kept=len(loaded_check.kept), dropped=drops)
            _count_drops(self._telemetry, drops)
            kept_ids = {str(candidate.id) for candidate in loaded_check.kept}
            distinct, late_duplicates = collapse_duplicates(
                [result for candidate, result in loaded if str(candidate.id) in kept_ids],
                lambda result: duplicate_identity(result.metadata),
                limit=pool,
            )
            results = list(distinct)
            direct = topology.flat
            if reranker is not None:
                results = await reranker.rerank(query, results)
                direct = in_result_order(direct, results)
            if selected.mode == RetrievalMode.FLAT:
                results = results[:top_k]
            else:
                results, tokens, excluded = select_evidence(
                    results, direct, top_k=top_k, policy=self._policy.topology
                )
                topology_diagnostics = budget_diagnostics(topology_diagnostics, tokens, excluded)
        if loaded_check.dropped:
            observation = GraphObservation()
        duration_ms = (perf_counter() - started) * 1_000
        diagnostics = search.diagnostics
        stale_count, unpublished_count, malformed_drops = public_drop_counts(drops)
        malformed_count = malformed_drops + load_failures
        candidate_hits = len(search.candidates) - loaded_check.dropped.get(
            DropReason.OUT_OF_SCOPE, 0
        )
        logger.info(
            "Completed authoritative retrieval",
            extra={
                "request_id": request_id,
                "tenant_id": tenant_id,
                "lane": selected.lane.value,
                "candidate_hits": candidate_hits,
                "stale_candidates": stale_count,
                "result_count": len(results),
                "duration_ms": duration_ms,
            },
        )
        return RuntimeRetrievalReport(
            request_id=request_id,
            lane=selected.lane,
            results=tuple(results),
            evidence=build_evidence_bundle(tuple(results), topology.evidence, topology_diagnostics),
            diagnostics=RetrievalDiagnostics(
                candidate_hits=candidate_hits,
                stale_candidates=stale_count,
                unpublished_candidates=unpublished_count,
                malformed_candidates=malformed_count,
                search_window=diagnostics.search_window,
                graph_nodes=observation.nodes,
                graph_relations=observation.relations,
                graph_truncated=observation.truncated,
                duration_ms=duration_ms,
                graph_documents=observation.documents,
                short_by=max(0, top_k - len(results)),
                topology=topology_diagnostics,
                duplicates_collapsed=diagnostics.collapsed_count + late_duplicates,
            ),
        )

    async def _attach_documents(
        self,
        context: StorageOperationContext,
        loaded: Sequence[tuple[VectorSearchResult, RetrievalResult]],
    ) -> list[tuple[VectorSearchResult, RetrievalResult]]:
        """Keep each hit paired with its own payload through enrichment and validation."""
        hosts = self._policy.object_store_hosts
        drafts = [
            draft_from_payload(candidate.payload, storage_hosts=hosts) for candidate, _ in loaded
        ]
        documents = await self._document_refs.resolve(context, drafts)
        return [
            (candidate, replace(result, document=document))
            for (candidate, result), document in zip(loaded, documents, strict=True)
        ]

    def _requested_reranker(
        self, options: RetrievalOptions, request_id: str
    ) -> PassageReranker | None:
        """Return the reranker when ``options`` ask for one and the catalog has one.

        A ``retrieval.rerank`` override can outlive the ``rerank`` section it was
        set against; that request is served unranked and logged.
        """
        if options.rerank and self._reranker is None:
            logger.warning(
                "Rerank requested but no rerank model is configured",
                extra={"request_id": request_id},
            )
        return self._reranker if options.rerank else None

    @staticmethod
    def _retrieval_context(
        *,
        request_id: str,
        tenant_id: str,
        access: AccessContext,
    ) -> StorageOperationContext:
        """Return the storage context of a caller's retrieval; ``tenant_id`` must be theirs."""
        if str(access.tenant_id) != tenant_id:
            raise ValueError("retrieval access tenant must match tenant_id")
        return StorageOperationContext.for_access(
            access,
            operation_kind="retrieval",
            idempotency_key=request_id,
        )

    async def aclose(self) -> None:
        """Run every close operation, newest first; a second call after success is a no-op.

        A failed close leaves the service open, so a caller can retry ``aclose`` and give
        the failed resources another attempt; close operations must be idempotent.

        Raises:
            BaseExceptionGroup: A close operation raised a non-``Exception`` such as
                ``KeyboardInterrupt``.
            ExceptionGroup: One or more close operations failed.
        """
        if self._closed:
            return
        results: list[BaseException] = []
        for close in reversed(self._close_resources):
            try:
                await close()
            except BaseException as error:  # noqa: BLE001 - every close runs; failures are re-raised as a group
                results.append(error)
        errors = [result for result in results if isinstance(result, Exception)]
        fatal = [
            result
            for result in results
            if isinstance(result, BaseException) and not isinstance(result, Exception)
        ]
        if fatal:
            raise BaseExceptionGroup("retrieval resource close failed", fatal)
        if errors:
            raise ExceptionGroup("retrieval resource close failed", errors)
        self._closed = True


def _asks_for_graph(options: RetrievalOptions) -> bool:
    """Return whether ``options`` reach a graph lane: a graph mode, observation or a facet."""
    filters = options.filters or VectorFilter()
    fields = (
        condition.field
        for clause in (filters.must, filters.should, filters.must_not)
        for condition in clause
    )
    return (
        options.mode is not RetrievalMode.FLAT
        or options.observe_graph
        or any(field.startswith(FACET_FILTER_PREFIX) for field in fields)
    )


def _count_drops(telemetry: RetrievalTelemetry, drops: Mapping[DropReason, int]) -> None:
    """Count one retrieval's final-check drops, logging a failed count by its error type only.

    Catches every ``Exception`` (BLE001) because a telemetry sink can fail in any way, and a
    failed count must never change the search's answer, nor must a log handler that raises.
    The error's message is never logged, because it can carry content.
    """
    try:
        telemetry.record_final_check_drops(drops)
    except Exception as error:  # noqa: BLE001
        with suppress(Exception):
            log_event(
                logger,
                TELEMETRY_FAILED_EVENT,
                level=logging.WARNING,
                recording_kind=_DROP_COUNT_RECORDING,
                error_type=type(error).__name__,
            )


def _request_drops(*checks: Mapping[DropReason, int]) -> Mapping[DropReason, int]:
    """Add up the drops of the search's last pass and of the check after loading."""
    total: Counter[DropReason] = Counter()
    for dropped in checks:
        total.update(dropped)
    return MappingProxyType(dict(total))


def _empty_report(request_id: str, lane: RetrievalLane, top_k: int) -> RuntimeRetrievalReport:
    """Return the report of a search that read nothing: no results, every count zero."""
    return RuntimeRetrievalReport(
        request_id=request_id,
        lane=lane,
        results=(),
        diagnostics=RetrievalDiagnostics(
            candidate_hits=0,
            stale_candidates=0,
            unpublished_candidates=0,
            malformed_candidates=0,
            search_window=0,
            graph_nodes=0,
            graph_relations=0,
            graph_truncated=False,
            duration_ms=0.0,
            short_by=top_k,
        ),
    )


def rerank_pool(top_k: int) -> int:
    """Return how many passages a rerank chooses ``top_k`` from.

    ``RERANK_POOL_FACTOR`` times ``top_k`` lets the model promote passages the
    vector ranking placed lower; ``RERANK_POOL_LIMIT`` keeps one request within
    the 100 documents a rerank search unit covers.
    """
    return max(top_k, min(top_k * RERANK_POOL_FACTOR, RERANK_POOL_LIMIT))


def in_result_order(
    direct: tuple[VectorSearchResult, ...], results: Sequence[RetrievalResult]
) -> tuple[VectorSearchResult, ...]:
    """Order direct hits as ``results`` are, so reserved evidence slots follow the rerank."""
    position = {result.id: index for index, result in enumerate(results)}
    return tuple(
        sorted(
            direct, key=lambda hit: position.get(str(hit.payload.get("chunk_id")), len(position))
        )
    )
