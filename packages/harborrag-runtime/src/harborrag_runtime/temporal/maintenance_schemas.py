"""Temporal payloads for maintenance workflows."""

from __future__ import annotations

from dataclasses import dataclass, field

from harborrag_core.ingestion.limits import validate_reindex_limit
from harborrag_core.ingestion.source_query import ProcessingProfileInput
from harborrag_runtime.temporal_models import TemporalWorkflowOptions


@dataclass(frozen=True, slots=True)
class ProjectionCleanupResult:
    """Counts of projection cleanup work.

    Attributes:
        claimed: Jobs the pass claimed, with any that another worker then took over.
        completed: Claimed jobs whose projections were deleted.
        cancelled: Claimed jobs skipped because the version is active.
        failed: Claimed jobs that raised.
        purged_versions: Retired versions the retention purge after a source's cleanup
            deleted. Defaulted, so results in older workflow histories still decode.
        purge_failed_versions: Retired versions whose purge failed.
    """

    claimed: int
    completed: int
    cancelled: int
    failed: int
    purged_versions: int = 0
    purge_failed_versions: int = 0

    def __post_init__(self) -> None:
        """Refuse a negative count, and more outcomes than claimed jobs."""
        counts = (
            self.claimed,
            self.completed,
            self.cancelled,
            self.failed,
            self.purged_versions,
            self.purge_failed_versions,
        )
        if any(count < 0 for count in counts):
            raise ValueError("cleanup counts must not be negative")
        if self.completed + self.cancelled + self.failed > self.claimed:
            raise ValueError("cleanup outcomes must not exceed claimed jobs")


@dataclass(frozen=True, slots=True)
class RelationRepairResult:
    """Counts from a relation repair."""

    repaired_documents: int
    resolved_relations: int
    unresolved_relations: int

    def __post_init__(self) -> None:
        """Refuse a negative count."""
        counts = (
            self.repaired_documents,
            self.resolved_relations,
            self.unresolved_relations,
        )
        if any(count < 0 for count in counts):
            raise ValueError("relation repair counts must not be negative")


@dataclass(frozen=True, slots=True)
class ReindexInput:
    """Input of a reindex workflow."""

    reindex_job_id: str
    tenant_id: str
    processing: ProcessingProfileInput
    document_id: str | None = None
    limit: int = 10_000
    workflow_options: TemporalWorkflowOptions = field(default_factory=TemporalWorkflowOptions)

    def __post_init__(self) -> None:
        """Refuse a blank identity and a limit out of range."""
        if not self.reindex_job_id.strip() or not self.tenant_id.strip():
            raise ValueError("reindex identities must be non-empty")
        validate_reindex_limit(self.limit)


@dataclass(frozen=True, slots=True)
class ReindexResult:
    """Result of a reindex workflow."""

    reindex_job_id: str
    status: str
    connector_call_count: int
    scanned_count: int
    processed_count: int
    published_count: int
    skipped_count: int
    failure_count: int
    last_error_code: str | None = None
