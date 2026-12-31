"""Read-only semantic expansion contracts.

Results remain source evidence. Every read that serves a caller takes the caller's access
context, and none of them reads a tenant whole.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_core.indexing import VectorSearchQuery, VectorSearchResult
from harborrag_core.security import AccessContext
from harborrag_core.storage import StorageOperationContext

from .extraction import EvidenceSpan
from .permissions import DerivedArtifactRecord
from .records import CanonicalAssertion, CanonicalMention


class RetrievalMode(StrEnum):
    """How a search uses the topology: passages alone, or expanded through entities."""

    FLAT = "flat"
    LOCAL_SEMANTIC = "local_semantic"


class TopologySearchPort(Protocol):
    """Topology reads filtered by the caller's permission snapshots.

    A caller with no readable snapshot reads nothing, whatever its scope. The lane is
    closed under ACL until the graph filter replaces these reads.
    """

    async def allowed_document_ids(
        self, tenant_id: str, *, access: AccessContext, limit: int = 10000
    ) -> tuple[str, ...]:
        """List the documents ``access`` may read, refusing more than ``limit``."""
        ...

    async def allowed_source_scope_ids(
        self, tenant_id: str, *, access: AccessContext, limit: int = 10000
    ) -> tuple[str, ...]:
        """List the source scopes ``access`` may read, refusing more than ``limit``."""
        ...

    async def authorized_document_ids(
        self, tenant_id: str, document_ids: tuple[str, ...], *, access: AccessContext
    ) -> set[str]:
        """Return the documents of ``document_ids`` that ``access`` may read."""
        ...

    async def authorized_source_scope_ids(
        self,
        tenant_id: str,
        source_scope_ids: tuple[str, ...],
        *,
        access: AccessContext,
    ) -> set[str]:
        """Return the source scopes of ``source_scope_ids`` that ``access`` may read."""
        ...

    async def active_mentions(  # noqa: PLR0913 - compatible API adds mandatory serving authorization
        self,
        tenant_id: str,
        *,
        labels: tuple[str, ...] = (),
        chunk_ids: tuple[str, ...] = (),
        entity_ids: tuple[str, ...] = (),
        limit: int = 100,
        access: AccessContext | None = None,
    ) -> tuple[CanonicalMention, ...]:
        """Return mentions of accepted builds whose permission snapshots ``access`` may read."""
        ...

    async def active_assertions(
        self,
        tenant_id: str,
        *,
        entity_ids: tuple[str, ...] = (),
        limit: int = 100,
        access: AccessContext | None = None,
    ) -> tuple[CanonicalAssertion, ...]:
        """Return assertions of accepted builds whose permission snapshots ``access`` may read."""
        ...

    async def eligible_build_ids(
        self, tenant_id: str, build_ids: tuple[str, ...], *, access: AccessContext | None = None
    ) -> set[str]:
        """Return the builds of ``build_ids`` that are current and that ``access`` may read."""
        ...

    async def eligible_artifact_ids(
        self, tenant_id: str, artifact_ids: tuple[str, ...], *, access: AccessContext | None = None
    ) -> set[str]:
        """Return the derived artifacts of ``artifact_ids`` that ``access`` may read."""
        ...


@dataclass(frozen=True, slots=True)
class EvidencePath:
    """Retrieval association only; does not entail a composed business fact.

    Attributes:
        seed_chunk_id: The chunk the walk started from.
        target_chunk_id: The chunk the walk reached.
        entity_ids: The entities the walk went through.
        assertion_ids: The assertions the walk followed.
        build_ids: The topology builds the walk read.
        kind: ``typed_path`` when the walk followed assertions, otherwise
            ``mention_incidence``.
    """

    seed_chunk_id: str
    target_chunk_id: str
    entity_ids: tuple[str, ...]
    assertion_ids: tuple[str, ...] = ()
    build_ids: tuple[str, ...] = ()
    kind: str = "mention_incidence"


@dataclass(frozen=True, slots=True)
class TopologyEvidence:
    """Why the topology supports one chunk.

    Attributes:
        chunk_id: The supported chunk.
        document_id: The chunk's document.
        document_version_id: The chunk's document version.
        build_ids: The topology builds the support came from.
        assertion_ids: The assertions that support the chunk.
        spans: The text spans the support rests on.
        paths: The walks that reached the chunk.
        assertions: The supporting assertions themselves.
        derived_artifact_ids: Derived artifacts that support the chunk.
        navigation_summaries: Hierarchy summaries shown beside the chunk.
    """

    chunk_id: str
    document_id: str
    document_version_id: str
    build_ids: tuple[str, ...]
    assertion_ids: tuple[str, ...] = ()
    spans: tuple[EvidenceSpan, ...] = ()
    paths: tuple[EvidencePath, ...] = ()
    assertions: tuple[CanonicalAssertion, ...] = ()
    derived_artifact_ids: tuple[str, ...] = ()
    navigation_summaries: tuple[dict[str, object], ...] = ()


@dataclass(frozen=True, slots=True)
class TopologyExpansion:
    """What one topology expansion found.

    Attributes:
        evidence: The supported chunks, at most the policy's candidate count.
        seed_entities: Entities the expansion started from.
        assertions: Assertions it followed.
        ambiguous_labels: Query labels that named more than one entity.
        truncated: A read or the candidate count cut the expansion short.
        suppressed_entities: Entities skipped for having too many mentions.
    """

    evidence: tuple[TopologyEvidence, ...] = ()
    seed_entities: int = 0
    assertions: int = 0
    ambiguous_labels: int = 0
    truncated: bool = False
    suppressed_entities: int = 0


class ContextualSearchPort(Protocol):
    """Search contextual points, each with the topology evidence behind it."""

    async def search(
        self, query: VectorSearchQuery, *, context: StorageOperationContext
    ) -> tuple[tuple[VectorSearchResult, TopologyEvidence], ...]:
        """Return each hit of ``query`` with the topology evidence behind it."""
        ...


class DerivedSearchPort(Protocol):
    """Read the active derived artifacts of a tenant."""

    async def active_derivations(
        self,
        tenant_id: str,
        *,
        access: AccessContext | None = None,
        artifact_kind: str | None = None,
        limit: int = 100,
    ) -> tuple[DerivedArtifactRecord, ...]:
        """Return active derived artifacts that ``access`` may read, of one kind if named."""
        ...


@dataclass(frozen=True, slots=True)
class TopologyDiagnostics:
    """How the topology took part in one search.

    Attributes:
        mode: The retrieval mode the search ran in.
        fallback: Why the search fell back to flat passages, or ``None``.
        seed_entities: Entities the expansion started from.
        assertions: Assertions the expansion followed.
        candidates: Supported chunks the search kept.
        rejected: Supported chunks the search dropped.
        ambiguous_labels: Query labels that named more than one entity.
        truncated: The expansion was cut short.
        suppressed_entities: Entities skipped for having too many mentions.
        policy_version: Version of the topology retrieval policy.
        context_tokens: Tokens of the final context.
        budget_excluded: Passages left out to fit the context budget.
    """

    mode: str = "flat"
    fallback: str | None = None
    seed_entities: int = 0
    assertions: int = 0
    candidates: int = 0
    rejected: int = 0
    ambiguous_labels: int = 0
    truncated: bool = False
    suppressed_entities: int = 0
    policy_version: str | None = None
    context_tokens: int = 0
    budget_excluded: int = 0


@dataclass(frozen=True, slots=True)
class EvidenceBundle:
    """The topology evidence behind one search's passages, grouped for a reader.

    Attributes:
        original_passages: The passages the search returned.
        relevant_assertions: The assertions that support them.
        evidence_paths: The walks that reached them.
        coverage_gaps: Codes of what the evidence may be missing.
        conflicting_evidence: Groups of assertion IDs that may contradict each other.
        navigation_summaries: Permission-safe hierarchy summaries, from a separate lane.
    """

    original_passages: tuple[RetrievalResult, ...] = ()
    relevant_assertions: tuple[CanonicalAssertion, ...] = ()
    evidence_paths: tuple[EvidencePath, ...] = ()
    coverage_gaps: tuple[str, ...] = ()
    conflicting_evidence: tuple[tuple[str, ...], ...] = ()
    navigation_summaries: tuple[dict[str, object], ...] = ()
