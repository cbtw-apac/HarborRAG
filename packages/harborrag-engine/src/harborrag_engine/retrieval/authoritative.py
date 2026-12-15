"""Vector search that over-fetches and keeps only hits that pass the access final check.

Every vector read carries the caller's scope, so the search never ranks a point outside it.
Each widening pass checks its whole window in one ``final_check``, and only the last pass's
drops are reported.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from harborrag_core.contracts.reader import RetrievalLane
from harborrag_core.indexing import (
    HybridSearchQuery,
    SparseSearchQuery,
    SparseVector,
    VectorAccess,
    VectorFilter,
    VectorSearchQuery,
    VectorSearchResult,
)
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.security import AccessScope
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion.projections.vector import EVIDENCE_INDEX
from harborrag_engine.security import AccessService, DropReason

from .candidate_refs import candidate_ref, public_drop_counts
from .duplicates import collapse_duplicates, duplicate_identity

_MINIMUM_WINDOW = 20
_MAXIMUM_WINDOW = 1_000
_WIDENING_MARGIN = 1.5
"""Headroom for a stale rate that worsens further down the ranking."""


def _next_window(window: int, *, accepted: int, wanted: int) -> int:
    """Widen to what this pass suggests is needed, not merely to double.

    Each pass re-reads the whole window from the start, because a larger
    ``top_k`` re-ranks globally rather than paging. Doubling therefore paid for
    60 + 120 + 240 + ... reads to reach a window the first pass already implied:
    if 60 candidates yielded 6 survivors and 10 are wanted, roughly 100 are
    needed, so going there directly costs one more read instead of three.

    The margin covers a stale rate that worsens further down the ranking, and
    the result is never narrower than doubling would have given.
    """
    projected = window * 2
    if accepted > 0:
        projected = max(projected, int(window * wanted / accepted * _WIDENING_MARGIN) + 1)
    return min(_MAXIMUM_WINDOW, projected)


class ProjectionSearchRepository(Protocol):
    """Search version-addressed vector projections within the caller's access."""

    async def search(
        self,
        query: VectorSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Return the points nearest the dense query vector."""
        ...

    async def sparse_search(
        self,
        query: SparseSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Return the points that best match the sparse query vector."""
        ...

    async def hybrid_search(
        self,
        query: HybridSearchQuery,
        *,
        access: VectorAccess,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Return the dense and sparse matches fused into one ranking."""
        ...


@dataclass(frozen=True, slots=True)
class AuthoritativeSearchRequest:
    """One search of the evidence index.

    Attributes:
        lane: Dense vectors, sparse terms, or both fused.
        top_k: Candidates wanted, from 1 to 100.
        dense_vector: Query vector of the dense and hybrid lanes.
        sparse_vector: Query vector of the sparse and hybrid lanes.
        filters: The caller's payload conditions.
        dense_weight: Weight of the dense lane in hybrid fusion, from 0 to 1.
    """

    lane: RetrievalLane
    top_k: int
    dense_vector: tuple[float, ...] | None = None
    sparse_vector: SparseVector | None = None
    filters: VectorFilter | None = None
    dense_weight: float = 0.7

    def __post_init__(self) -> None:
        """Reject a ``top_k`` or weight out of range, or a lane without its query vector."""
        if not 1 <= self.top_k <= 100:
            raise ValueError("authoritative search top_k must be between 1 and 100")
        if self.lane in {RetrievalLane.DENSE, RetrievalLane.HYBRID}:
            if not self.dense_vector:
                raise ValueError("dense and hybrid retrieval require a dense vector")
        if self.lane in {RetrievalLane.SPARSE, RetrievalLane.HYBRID}:
            if self.sparse_vector is None:
                raise ValueError("sparse and hybrid retrieval require a sparse vector")
        if not 0 <= self.dense_weight <= 1:
            raise ValueError("dense retrieval weight must be between zero and one")


@dataclass(frozen=True, slots=True)
class AuthoritativeSearchDiagnostics:
    """What one authoritative search read and dropped.

    Attributes:
        candidate_count: Hits the last window returned, apart from those outside the scope.
        accepted_count: Hits that passed the final check.
        stale_count: Hits dropped because their version is not the document's ACTIVE one.
        unpublished_count: Hits dropped because the permission store does not know their
            document.
        malformed_count: Hits dropped because their payload names no document or version.
        search_window: Hits the last pass asked for. When hits outside the caller's access
            were dropped, only as many as the caller's own hits explain, because a wider
            window would reveal that hidden documents matched.
        exhausted: The last window held fewer hits than it asked for.
        collapsed_count: Accepted hits dropped because a better-ranked hit had the same text.
    """

    candidate_count: int
    accepted_count: int
    stale_count: int
    unpublished_count: int
    malformed_count: int
    search_window: int
    exhausted: bool
    collapsed_count: int = 0


@dataclass(frozen=True, slots=True)
class AuthoritativeSearchResult:
    """The accepted candidates of one search, best first, with its diagnostics.

    Attributes:
        candidates: Accepted, distinct hits, at most the requested ``top_k``.
        diagnostics: What the search read and dropped.
        drops: Hits the last pass's final check dropped, per reason, out-of-scope ones
            included; for telemetry, never for a caller.
    """

    candidates: tuple[VectorSearchResult, ...]
    diagnostics: AuthoritativeSearchDiagnostics
    drops: Mapping[DropReason, int]


class AuthoritativeProjectionSearch:
    """Over-fetch vector candidates and keep only those that pass the access final check.

    A hit is kept when the permission store says its document lies in the caller's scope
    and its version is the ACTIVE one. The retrieval service checks the loaded evidence
    once more afterward.

    Args:
        repository: Vector store holding the evidence index.
        access: Access service whose final check every pass's hits go through.
        over_fetch_factor: Hits the first pass reads per wanted candidate, from 1 to 10.
    """

    def __init__(
        self,
        repository: ProjectionSearchRepository,
        access: AccessService,
        *,
        over_fetch_factor: int,
    ) -> None:
        self._repository = repository
        self._access = access
        self._over_fetch_factor = over_fetch_factor

    async def search(
        self,
        request: AuthoritativeSearchRequest,
        *,
        access: AccessScope,
        context: StorageOperationContext,
    ) -> AuthoritativeSearchResult:
        """Search the evidence index within ``access``, widening until enough hits pass the check.

        Collapsing duplicates before truncation refills a page of one repeated sentence from
        the rest of the window, and the window widens when it holds too few distinct hits,
        as it does for dropped ones.

        Args:
            request: Lane, query vectors, filters and how many candidates are wanted.
            access: The caller's scope; every pass reads and is checked within it.
            context: Storage context of the caller.

        Returns:
            The accepted candidates, and the diagnostics and drops of the last pass.

        Raises:
            HarborAuthorizationUnavailableError: The permission store could not be read;
                no candidate is returned.
        """
        first_window = min(
            _MAXIMUM_WINDOW,
            max(_MINIMUM_WINDOW, request.top_k * self._over_fetch_factor),
        )
        window = first_window
        while True:
            evidence = await self._search_collection(
                EVIDENCE_INDEX,
                request,
                top_k=window,
                access=access,
                context=context,
            )
            checked = await self._access.final_check(access, evidence, ref=candidate_ref)
            distinct, collapsed = collapse_duplicates(
                checked.kept,
                lambda candidate: duplicate_identity(candidate.payload),
                limit=request.top_k,
            )
            accepted = distinct[: request.top_k]
            exhausted = len(evidence) < window
            if len(accepted) >= request.top_k or exhausted or window == _MAXIMUM_WINDOW:
                stale, unpublished, malformed = public_drop_counts(checked.dropped)
                out_of_scope = checked.dropped.get(DropReason.OUT_OF_SCOPE, 0)
                candidate_count = len(evidence) - out_of_scope
                shown_window = max(first_window, candidate_count) if out_of_scope else window
                return AuthoritativeSearchResult(
                    candidates=accepted,
                    diagnostics=AuthoritativeSearchDiagnostics(
                        candidate_count=candidate_count,
                        accepted_count=len(checked.kept),
                        stale_count=stale,
                        unpublished_count=unpublished,
                        malformed_count=malformed,
                        search_window=shown_window,
                        exhausted=exhausted,
                        collapsed_count=collapsed,
                    ),
                    drops=checked.dropped,
                )
            window = _next_window(window, accepted=len(distinct), wanted=request.top_k)

    async def _search_collection(
        self,
        collection: str,
        request: AuthoritativeSearchRequest,
        *,
        top_k: int,
        access: AccessScope,
        context: StorageOperationContext,
    ) -> list[VectorSearchResult]:
        """Read the ``top_k`` best hits of ``request``'s lane within ``access``."""
        if request.lane == RetrievalLane.DENSE:
            if request.dense_vector is None:
                raise HarborInvariantError("request.dense_vector must not be None here")
            return await self._repository.search(
                VectorSearchQuery(
                    index_name=collection,
                    vector=list(request.dense_vector),
                    top_k=top_k,
                    filters=request.filters,
                ),
                access=access,
                context=context,
            )
        if request.lane == RetrievalLane.SPARSE:
            if request.sparse_vector is None:
                raise HarborInvariantError("request.sparse_vector must not be None here")
            return await self._repository.sparse_search(
                SparseSearchQuery(
                    index_name=collection,
                    sparse_vector=request.sparse_vector,
                    top_k=top_k,
                    filters=request.filters,
                ),
                access=access,
                context=context,
            )
        if request.dense_vector is None:
            raise HarborInvariantError("request.dense_vector must not be None here")
        if request.sparse_vector is None:
            raise HarborInvariantError("request.sparse_vector must not be None here")
        return await self._repository.hybrid_search(
            HybridSearchQuery(
                index_name=collection,
                vector=list(request.dense_vector),
                sparse_vector=request.sparse_vector,
                dense_weight=request.dense_weight,
                top_k=top_k,
                filters=request.filters,
            ),
            access=access,
            context=context,
        )
