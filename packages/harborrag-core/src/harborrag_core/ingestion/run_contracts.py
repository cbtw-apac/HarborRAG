"""Run kinds, pinned run settings and the submissions that start an ingestion run."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeGuard

from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.limits import (
    MAX_RETRY_DOCUMENT_IDS,
    validate_discovery_concurrency,
    validate_discovery_page_size,
    validate_document_concurrency,
    validate_source_orchestration_limits,
)
from harborrag_core.ingestion.source_query import ProcessingProfileInput, SourceQuery


class RunKind(StrEnum):
    """The workflow an ingestion run executes as, named by its workflow id prefix."""

    SOURCE = "harborrag-source"
    RETRY = "harborrag-retry"

    @classmethod
    def of(cls, request: Mapping[str, object]) -> RunKind:
        """Return the kind of the run whose stored request is ``request``."""
        return cls.RETRY if request.get("retry_of") else cls.SOURCE

    def workflow_id(self, task_id: str) -> str:
        """Return the workflow id of run ``task_id``."""
        return f"{self.value}:{task_id}"


@dataclass(frozen=True, slots=True)
class SourceSubmission:
    """Secret-free request resolved against the configured connector catalog.

    Attributes:
        task_id: The run to start.
        tenant_id: Tenant that owns the connection.
        connector_name: Connection name the catalog resolves.
        connection_id: Stored connection the run reads, when it has one.
        source_scope_id: Scope inside the connection, or ``None`` for its default.
        query: Filters that narrow what the connector lists.
        force_reprocess: Reprocess documents whose identity is unchanged.
        discovery_page_size: Items requested per discovery page.
        discovery_concurrency: Discovery pages fetched at once.
        document_concurrency: Documents processed at once; ``None`` defers to the
            run settings, then the deployment.
        missing_threshold: Consecutive completed scans an item must be missing from
            before it is removed.
        batch_size: Documents per batch; ``None`` defers to the run settings, then the
            deployment.
        continue_after_batches: Batches a source workflow completes before it
            continues as new.
    """

    task_id: str
    tenant_id: str
    connector_name: str
    connection_id: str | None = None
    source_scope_id: str | None = None
    query: SourceQuery = SourceQuery()
    force_reprocess: bool = False
    discovery_page_size: int = 50
    discovery_concurrency: int = 4
    document_concurrency: int | None = None
    missing_threshold: int = 2
    batch_size: int | None = None
    continue_after_batches: int = 25


@dataclass(frozen=True, slots=True)
class RunSettings:
    """Overridden ``next_ingestion`` settings pinned for one run.

    ``None`` leaves the boot knob in charge.

    Attributes:
        settings_revision: Revision label the values were resolved at.
        pdf_parser: PDF backend override.
        chunk_max_tokens: Cap on every chunking profile's hard maximum.
        document_concurrency: Concurrent documents override.
        activity_timeout_seconds: Document activity start-to-close timeout override.
        max_attempts: Document activity retry count override.
        batch_size: Documents per batch workflow override.
        max_document_mb: Largest document size in megabytes a capture will fetch.
        file_types: File extensions a capture will fetch.
        max_pdf_pages: Largest PDF page count a capture will accept.
        ocr_enabled: Whether OCR runs on scanned PDFs and image documents.
        ocr_languages: Languages the OCR engine recognizes.
        chunk_overlap_tokens: Tokens repeated between consecutive chunks.
        embedding_batch_size: Chunks embedded per encoding API call.
    """

    settings_revision: str
    pdf_parser: str | None = None
    chunk_max_tokens: int | None = None
    document_concurrency: int | None = None
    activity_timeout_seconds: int | None = None
    max_attempts: int | None = None
    batch_size: int | None = None
    max_document_mb: int | None = None
    file_types: tuple[str, ...] | None = None
    max_pdf_pages: int | None = None
    ocr_enabled: bool | None = None
    ocr_languages: tuple[str, ...] | None = None
    chunk_overlap_tokens: int | None = None
    embedding_batch_size: int | None = None

    def to_json(self) -> dict[str, object]:
        """Return the JSON-safe form stored in task requests and plans."""
        return {
            "settings_revision": self.settings_revision,
            "pdf_parser": self.pdf_parser,
            "chunk_max_tokens": self.chunk_max_tokens,
            "document_concurrency": self.document_concurrency,
            "activity_timeout_seconds": self.activity_timeout_seconds,
            "max_attempts": self.max_attempts,
            "batch_size": self.batch_size,
            "max_document_mb": self.max_document_mb,
            "file_types": list(self.file_types) if self.file_types is not None else None,
            "max_pdf_pages": self.max_pdf_pages,
            "ocr_enabled": self.ocr_enabled,
            "ocr_languages": (list(self.ocr_languages) if self.ocr_languages is not None else None),
            "chunk_overlap_tokens": self.chunk_overlap_tokens,
            "embedding_batch_size": self.embedding_batch_size,
        }

    @classmethod
    def from_json(cls, value: object) -> RunSettings | None:
        """Rebuild from :meth:`to_json`; ``None`` for anything that is not a stored run.

        A field of the wrong type, such as a boolean where a count belongs, makes the
        whole value ``None``, so a damaged request never pins a setting.
        """
        if not isinstance(value, dict):
            return None
        revision = value.get("settings_revision")
        pdf_parser = value.get("pdf_parser")
        max_tokens = value.get("chunk_max_tokens")
        concurrency = value.get("document_concurrency")
        activity_timeout_seconds = value.get("activity_timeout_seconds")
        max_attempts = value.get("max_attempts")
        batch_size = value.get("batch_size")
        max_document_mb = value.get("max_document_mb")
        file_types = value.get("file_types")
        max_pdf_pages = value.get("max_pdf_pages")
        ocr_enabled = value.get("ocr_enabled")
        ocr_languages = value.get("ocr_languages")
        chunk_overlap_tokens = value.get("chunk_overlap_tokens")
        embedding_batch_size = value.get("embedding_batch_size")
        if (
            not isinstance(revision, str)
            or not (pdf_parser is None or isinstance(pdf_parser, str))
            or not _is_optional_count(max_tokens)
            or not _is_optional_count(concurrency)
            or not _is_optional_count(activity_timeout_seconds)
            or not _is_optional_count(max_attempts)
            or not _is_optional_count(batch_size)
            or not _is_optional_count(max_document_mb)
            or not (file_types is None or _is_string_list(file_types))
            or not _is_optional_count(max_pdf_pages)
            or not (ocr_enabled is None or isinstance(ocr_enabled, bool))
            or not (ocr_languages is None or _is_string_list(ocr_languages))
            or not _is_optional_count(chunk_overlap_tokens)
            or not _is_optional_count(embedding_batch_size)
        ):
            return None
        return cls(
            revision,
            pdf_parser,
            max_tokens,
            concurrency,
            activity_timeout_seconds,
            max_attempts,
            batch_size,
            max_document_mb,
            tuple(file_types) if file_types is not None else None,
            max_pdf_pages,
            ocr_enabled,
            tuple(ocr_languages) if ocr_languages is not None else None,
            chunk_overlap_tokens,
            embedding_batch_size,
        )


def _is_optional_count(value: object) -> TypeGuard[int | None]:
    """Return whether ``value`` is ``None`` or an integer, refusing ``True`` and ``False``."""
    return value is None or type(value) is int


def _is_string_list(value: object) -> TypeGuard[list[str]]:
    """Return whether ``value`` is a list of strings."""
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


@dataclass(frozen=True, slots=True)
class PreparedSourceSubmission:
    """Resolved ingestion input without workflow history or provider options.

    Attributes:
        task_id: The run, at most 128 characters.
        tenant_id: Tenant that owns the connection.
        connector_name: Connection name the catalog resolved.
        connector_type: Connector type of the connection, such as ``jira``.
        connection_id: Stored connection the run reads.
        source_scope_id: Scope inside the connection.
        configuration_fingerprint: Fingerprint of the connection snapshot the run uses.
        processing: The run's processing identity.
        query: Filters that narrow what the connector lists.
        force_reprocess: Reprocess documents whose identity is unchanged.
        discovery_page_size: Items requested per discovery page.
        discovery_concurrency: Discovery pages fetched at once.
        document_concurrency: Documents processed at once.
        missing_threshold: Consecutive completed scans an item must be missing from
            before it is removed.
        batch_size: Documents per batch, from 1 to 500.
        continue_after_batches: Batches a source workflow completes before it
            continues as new, from 1 to 100.
        run_settings: Settings pinned for the run, or ``None`` for the boot values.
        labels: Access labels of the connection, in ``tenant_id``. ``None`` only on a
            run submitted before labels existed.
    """

    task_id: str
    tenant_id: str
    connector_name: str
    connector_type: str
    connection_id: str
    source_scope_id: str
    configuration_fingerprint: str
    processing: ProcessingProfileInput
    query: SourceQuery = SourceQuery()
    force_reprocess: bool = False
    discovery_page_size: int = 50
    discovery_concurrency: int = 4
    document_concurrency: int = 8
    missing_threshold: int = 2
    batch_size: int = 200
    continue_after_batches: int = 25
    run_settings: RunSettings | None = None
    labels: SourceLabels | None = None

    def __post_init__(self) -> None:
        """Reject blank identities, oversized task ids, out-of-range limits and foreign labels."""
        identities = (
            self.task_id,
            self.tenant_id,
            self.connector_name,
            self.connector_type,
            self.connection_id,
            self.source_scope_id,
            self.configuration_fingerprint,
        )
        if any(not value.strip() for value in identities):
            raise ValueError("source input identities must be non-empty")
        if len(self.task_id) > 128:
            raise ValueError("source task ID must not exceed 128 characters")
        validate_source_orchestration_limits(
            batch_size=self.batch_size, continue_after_batches=self.continue_after_batches
        )
        validate_document_concurrency(self.document_concurrency)
        validate_discovery_page_size(self.discovery_page_size)
        validate_discovery_concurrency(self.discovery_concurrency)
        if self.missing_threshold < 1:
            raise ValueError("missing_threshold must be positive")
        if self.labels is not None and self.labels.tenant_id != self.tenant_id:
            raise ValueError("source labels must belong to the run's tenant")


@dataclass(frozen=True, slots=True)
class IngestionRetryRequest:
    """Request to retry the named failed documents of one finished run.

    Attributes:
        retry_task_id: The retry run to start.
        original_task_id: The finished run whose documents are retried.
        tenant_id: Tenant that owns both runs.
        document_ids: Unique failed documents to retry, at least one.
        document_concurrency: Documents processed at once, from 1 to 100.
    """

    retry_task_id: str
    original_task_id: str
    tenant_id: str
    document_ids: tuple[str, ...]
    document_concurrency: int = 8

    def __post_init__(self) -> None:
        """Reject blank identities, empty, duplicate or too many document ids, and bad concurrency."""
        if any(
            not value.strip()
            for value in (self.retry_task_id, self.original_task_id, self.tenant_id)
        ):
            raise ValueError("retry task identities must be non-empty")
        if not self.document_ids or any(not value.strip() for value in self.document_ids):
            raise ValueError("retry task document IDs must be non-empty")
        if len(self.document_ids) > MAX_RETRY_DOCUMENT_IDS:
            raise ValueError(
                f"retry task document IDs must number at most {MAX_RETRY_DOCUMENT_IDS}"
            )
        if len(set(self.document_ids)) != len(self.document_ids):
            raise ValueError("retry task document IDs must be unique")
        if not 1 <= self.document_concurrency <= 100:
            raise ValueError("retry document_concurrency must be between 1 and 100")
