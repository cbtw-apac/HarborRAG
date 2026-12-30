"""Base and shared HarborRAG error types.

Messages carry IDs and fixed codes only, never document content, names or secrets.
"""

from collections.abc import Mapping
from enum import StrEnum
from typing import ClassVar


class HarborError(Exception):
    """Base HarborRAG error."""


class HarborConnectionError(HarborError):
    """A connection to an external service failed."""


class HarborConfigurationError(HarborError):
    """Configuration is invalid."""


class HarborCapabilityError(HarborError):
    """Requested capability is not supported."""


class HarborSecurityError(HarborError):
    """Security policy rejected an operation."""


class HarborAccessFilterRequiredError(HarborSecurityError):
    """A vector or graph read arrived without an access filter, so it was refused."""

    error_code = "access_filter_required"


class GraphSearchClosedError(HarborSecurityError):
    """Graph search is closed until graph reads carry an access filter."""

    error_code = "graph_search_closed"


class ClosedUnderAclError(HarborSecurityError):
    """The route is closed to every caller until it carries an access filter."""

    error_code = "closed_under_acl"

    def __init__(self) -> None:
        super().__init__("closed under ACL")


class TenantRequiredError(HarborError):
    """The credential holds several tenants and the request names none."""

    error_code = "tenant_required"


class HarborDeadlineExceeded(HarborError):
    """Operation exceeded its deadline."""


class HarborRateLimitError(HarborError):
    """Caller exceeded an API or provider-owned capacity limit."""

    def __init__(self, message: str, *, retry_after_seconds: int = 60) -> None:
        super().__init__(message)
        self.details: dict[str, object] = {"retry_after_seconds": retry_after_seconds}


class HarborNotFoundError(HarborError):
    """Request resource does not exist."""


class HarborNoIndexedContentError(HarborError):
    """Nothing has been ingested yet, so there is nothing to retrieve over.

    Distinct from ``HarborNotFoundError`` (the caller named something that
    does not exist) and from an unavailable backend: the service is healthy
    and the request is well-formed, the index simply has no content. That is
    a state the caller resolves by ingesting, so it must not be reported as a
    fault they should retry.
    """


class HarborSecretDecryptionError(HarborError):
    """A stored secret exists but cannot be decrypted with the configured key.

    Distinct from HarborNotFoundError: the ref is real and the row is present,
    but decryption failed -- almost always a key-rotation mistake (the secret
    was encrypted under a key that is no longer configured), not a missing
    resource. Conflating the two would mask that operational failure as an
    ordinary 404.
    """


class HarborUnavailableError(HarborError):
    """A required backing service is not configured or reachable."""


class HarborAuthorizationUnavailableError(HarborUnavailableError):
    """The server could not verify the current reader authorization decision."""


class KeyChecksBusyError(HarborAuthorizationUnavailableError):
    """Too many keys nobody verified lately wait to be checked, so this one was not.

    Nothing is known about the key, which may be invented, so it must open no session.

    Attributes:
        retry_after_seconds: How long a client should wait before it sends the key again.
    """

    retry_after_seconds: ClassVar[int] = 1


class AccessChangeNotAppliedError(HarborAuthorizationUnavailableError):
    """The access store failed before it committed the change, so nothing was changed.

    After a plain ``HarborAuthorizationUnavailableError`` from a change, the commit's
    outcome is unknown.
    """


class HarborValidationError(HarborError):
    """Request payload failed domain validation."""

    def __init__(self, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, object] = details or {}


class HarborConflictError(HarborError):
    """Operation conflicts with current resource state."""


class HarborPreconditionFailedError(HarborConflictError):
    """A conditional write found a different resource version than the caller expected."""

    error_code = "precondition_failed"


class HarborImmutableFieldError(HarborConflictError):
    """A write tried to change a field that is fixed once the resource exists."""

    error_code = "immutable_field"

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, object] = {"field": field} if field else {}


class HarborAlreadyExistsError(HarborConflictError):
    """The resource already exists; ``details`` names the existing one."""

    error_code = "already_exists"

    def __init__(self, message: str, *, existing_id: str) -> None:
        super().__init__(message)
        self.details: dict[str, object] = {"existing_id": existing_id}


class HarborAlreadyRunningError(HarborConflictError):
    """A run, sync or job is already active for the resource; ``details`` points to it."""

    error_code = "already_running"

    def __init__(self, message: str, *, details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, object] = details or {}


class HarborInUseError(HarborConflictError):
    """Other resources still depend on this one; ``details`` lists them."""

    error_code = "in_use"

    def __init__(self, message: str, *, details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, object] = details or {}


class HarborAuthError(HarborError):
    """Authentication failed, or the principal lacks the required role.

    forbidden=False -> not authenticated (401); True -> authenticated
    but not allowed (403)
    """

    def __init__(self, message: str, *, forbidden: bool = False) -> None:
        super().__init__(message)
        self.forbidden = forbidden


class UnknownReferenceError(HarborValidationError):
    """A project or connection the request names does not exist in the tenant."""

    error_code = "reference_not_found"


class ConnectionOutOfScopeError(HarborValidationError):
    """A requested connection sits outside the session's or the question's projects."""

    error_code = "connection_out_of_scope"


class MappingGap(StrEnum):
    """Why a connection cannot be mapped to its tenant, project and source labels."""

    PROJECT_MISSING = "project_missing"
    PROJECT_IN_OTHER_TENANT = "project_in_other_tenant"
    SOURCE_MISSING = "source_missing"
    CHANGED_SINCE_SUBMISSION = "changed_since_submission"


class LabelGap(StrEnum):
    """Which part of an ingestion run lacks valid tenant, project and source labels."""

    RUN_UNLABELLED = "run_unlabelled"
    DOCUMENT_UNLABELLED = "document_unlabelled"
    DOCUMENT_MISMATCH = "document_mismatch"
    CHUNK_UNLABELLED = "chunk_unlabelled"
    GRAPH_UNLABELLED = "graph_unlabelled"


_MAPPING_GAP_MESSAGES: Mapping[MappingGap, str] = {
    MappingGap.PROJECT_MISSING: "the connection's project does not exist",
    MappingGap.PROJECT_IN_OTHER_TENANT: "the connection's project belongs to another tenant",
    MappingGap.SOURCE_MISSING: "the connection has no source record",
    MappingGap.CHANGED_SINCE_SUBMISSION: (
        "the connection's project or source changed after the run was submitted"
    ),
}
_LABEL_GAP_MESSAGES: Mapping[LabelGap, str] = {
    LabelGap.RUN_UNLABELLED: "the ingestion run carries no source labels",
    LabelGap.DOCUMENT_UNLABELLED: "the document has no source labels",
    LabelGap.DOCUMENT_MISMATCH: "the document's source labels do not match",
    LabelGap.CHUNK_UNLABELLED: "a chunk of the document version lacks valid source labels",
    LabelGap.GRAPH_UNLABELLED: "a graph record cannot be labelled for this source",
}


class SourceMappingError(HarborValidationError):
    """A connection cannot be mapped to its tenant, project and source labels.

    Nothing is ingested for it. Retrying the same run cannot help until the connection
    or its project is fixed. The message is fixed per gap and ``details`` holds only the gap.

    Args:
        gap: Which part of the mapping is missing or wrong.

    Attributes:
        error_code: Catalogue code a transport answers with.
        gap: Which part of the mapping is missing or wrong.
    """

    error_code = "source_mapping_invalid"
    gap: MappingGap

    def __init__(self, gap: MappingGap) -> None:
        super().__init__(_MAPPING_GAP_MESSAGES[gap], {"gap": gap.value})
        self.gap = gap


class SourceLabelsInvalidError(HarborValidationError):
    """A run, document, chunk or graph record lacks valid source labels.

    The version is not published. The message is fixed per gap and ``details`` holds
    only the gap.

    Args:
        gap: Which record lacks valid labels.

    Attributes:
        error_code: Safe code recorded for the failed document.
        gap: Which record lacks valid labels.
    """

    error_code = "source_labels_invalid"
    gap: LabelGap

    def __init__(self, gap: LabelGap) -> None:
        super().__init__(_LABEL_GAP_MESSAGES[gap], {"gap": gap.value})
        self.gap = gap


class CanaryRefusal(StrEnum):
    """Why the canary reset refused to run."""

    NOT_DEV = "not_dev"
    NOT_A_TEST_TENANT = "not_a_test_tenant"
    FOREIGN_SOURCE = "foreign_source"
    NO_ACTING_ADMIN = "no_acting_admin"


_CANARY_FIXES: Mapping[CanaryRefusal, str] = {
    CanaryRefusal.NO_ACTING_ADMIN: (
        "the corpus admin needs an admin grant on the whole tenant; as a current admin of"
        " the tenant, create the corpus admin user if it is missing and add it to a group"
        " that holds that grant, then reset again"
    ),
}


class CanaryResetRefusedError(HarborValidationError):
    """The canary reset refused to run, or to go on with one tenant.

    It runs only in dev, only on the canary corpus's test tenants, and only when those
    tenants hold no source the corpus does not name. Those refusals come before anything
    is written. ``NO_ACTING_ADMIN`` means the corpus admin of a tenant can no longer act.
    It comes before anything is written to that tenant. Tenants reset before it keep their
    users, groups and grants, and the keys issued for them are revoked. The message names
    the reason, the tenant, the source key and the fix, never a key, an email or document
    text.

    Args:
        reason: Which rule refused the reset.
        tenant_id: Tenant that broke the rule, or ``None`` when no tenant did.
        source_key: Source the corpus does not name, or ``None``.

    Attributes:
        reason: Which rule refused the reset.
        tenant_id: Tenant that broke the rule, or ``None``.
        source_key: Source the corpus does not name, or ``None``.
    """

    reason: CanaryRefusal
    tenant_id: str | None
    source_key: str | None

    def __init__(
        self, reason: CanaryRefusal, *, tenant_id: str | None = None, source_key: str | None = None
    ) -> None:
        parts = [f"canary reset refused: {reason.value}"]
        if tenant_id is not None:
            parts.append(f"tenant {tenant_id}")
        if source_key is not None:
            parts.append(f"source {source_key}")
        message = ", ".join(parts)
        if reason in _CANARY_FIXES:
            message = f"{message}: {_CANARY_FIXES[reason]}"
        super().__init__(message, {"reason": reason.value})
        self.reason = reason
        self.tenant_id = tenant_id
        self.source_key = source_key


class ChatModelUnavailableError(HarborUnavailableError):
    """No chat model answered: none is configured, or the provider is down."""

    error_code = "llm_unavailable"


class ModeUnavailableError(HarborValidationError):
    """The chat mode is not enabled on this install."""

    error_code = "mode_unavailable"


class CompletionInProgressError(HarborConflictError):
    """The first request with this idempotency key is still being answered."""

    error_code = "session_busy"


class StorageNotFoundError(RuntimeError):
    """A storage backend has no record of the requested resource.

    Base class of the adapter-level not-found error, so use cases catch it without
    importing an adapter.
    """


class IngestionNotFoundError(HarborNotFoundError):
    """The named ingestion does not exist for the caller's tenant."""

    error_code = "not_found"


class ScheduleNotFoundError(HarborNotFoundError):
    """The named schedule does not exist for the caller's tenant."""

    error_code = "not_found"


class ScheduleIdTakenError(HarborConflictError):
    """A create-only write named a ``schedule_id`` the tenant already uses."""

    error_code = "already_exists"


class SourceNotFoundError(HarborNotFoundError):
    """The source a schedule names, its project or its connection, does not exist."""

    error_code = "not_found"


class SourceScheduleExistsError(HarborConflictError):
    """The source already has a schedule; one schedule per source.

    ``details`` names the existing schedule when it is known.
    """

    error_code = "already_exists"

    def __init__(self, message: str, *, details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, object] = details or {}


class IngestionAlreadyCompletedError(HarborConflictError):
    """The ingestion already reached a terminal state."""

    error_code = "invalid_state"


class IngestionAlreadyPausedError(HarborConflictError):
    """The ingestion is already paused."""

    error_code = "invalid_state"


class IngestionAlreadyRunningError(HarborConflictError):
    """The ingestion is already running."""

    error_code = "already_running"


class IngestionActionStateError(HarborConflictError):
    """The requested action is not allowed in the ingestion's current state."""

    error_code = "invalid_state"


class IngestionIdempotencyConflictError(HarborConflictError):
    """An idempotency key was reused for a different ingestion request."""

    error_code = "invalid_state"


class IngestionRetryConflictError(HarborConflictError):
    """The run has nothing to retry, has not ended, or was processed with another profile."""

    error_code = "invalid_state"


class IngestionCursorError(HarborValidationError):
    """A pagination cursor is malformed or does not match the request filters."""

    error_code = "validation_error"


class IngestionFailureIdError(HarborValidationError):
    """A failure ID is malformed."""

    error_code = "validation_error"
