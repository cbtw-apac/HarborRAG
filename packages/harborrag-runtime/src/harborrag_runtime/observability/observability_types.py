from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum


class IngestionStage(StrEnum):
    DISCOVERY = "discovery"
    FETCH = "fetch"
    PARSE_NORMALIZE = "parse_normalize"
    CONTENT_SYNC = "content_sync"
    CANONICAL_PERSIST = "canonical_persist"
    CHUNK = "chunk"
    ENCODE = "encode"
    RELATION_BUILD = "relation_build"
    PROJECTION_BUILD = "projection_build"
    QDRANT_WRITE = "qdrant_write"
    FALKORDB_WRITE = "falkordb_write"
    VERIFICATION = "verification"
    PUBLICATION = "publication"
    FAILURE_CAPTURE = "failure_capture"
    FINALIZATION = "finalization"
    CANCELLATION = "cancellation"
    CONTROL = "control"
    CLEANUP = "cleanup"
    RELATION_REPAIR = "relation_repair"
    REINDEX = "reindex"


class DocumentMetricOutcome(StrEnum):
    DISCOVERED = "discovered"
    ADMITTED = "admitted"
    SKIPPED = "skipped"
    ACTIVATED = "activated"
    FAILED = "failed"
    REPLAYED = "replayed"


class ArtifactMetricKind(StrEnum):
    RAW = "raw"
    CANONICAL = "canonical"


class ChunkMetricKind(StrEnum):
    ROUTE = "route"
    EVIDENCE = "evidence"
    TABLE = "table"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class ScheduleState:
    """What the worker reports about one Temporal schedule.

    Attributes:
        paused: The schedule is paused now.
        expected_paused: The schedule is meant to be paused.
        skipped_overlap: How many runs were skipped because the last one still ran.
        longest_gap: The longest time between its upcoming runs; ``None`` when fewer
            than two are known.
    """

    paused: bool
    expected_paused: bool
    skipped_overlap: int
    longest_gap: timedelta | None = None
