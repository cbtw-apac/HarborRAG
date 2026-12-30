"""Storage error types that carry sanitized diagnostic context."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from harborrag_core.contracts.errors import HarborUnavailableError, StorageNotFoundError
from harborrag_core.storage import StorageFamily


@dataclass(slots=True)
class StorageErrorContext:
    """Carries sanitized diagnostic context for a storage failure."""

    family: StorageFamily
    backend: str
    instance_name: str
    operation: str
    retryable: bool = False
    status_code: str | int | None = None
    provider_request_id: str | None = None
    tenant_id: str | None = None
    resource_name: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class MissingOptionalDependencyError(ImportError):
    """A provider needs an optional extra that is not installed.

    Providers used to signal this by raising ``ImportError`` with an exact
    wording that the registry matched with a regular expression. A provider
    that worded it differently, or an ``ImportError`` raised by a transitive
    import, fell through as a bare traceback instead of the configuration
    error naming the extra. The message is still formatted the same way so
    existing tests and log lines are unchanged.

    Args:
        distribution: Package the provider needs, for the registry to name.
    """

    def __init__(self, distribution: str) -> None:
        super().__init__(f"{distribution} is not installed")
        self.distribution = distribution


class SchemaAheadOfBuildError(RuntimeError):
    """The control database is stamped at a revision this build does not ship.

    A newer build migrated it, so there is no path to this build's head, and running this
    build's code against the newer schema is unsafe. The message names both revisions
    and the two ways out, instead of leaving them in an Alembic traceback.

    Args:
        database_revision: Revision the database is at.
        build_head: Newest revision this build ships.
    """

    def __init__(self, *, database_revision: str, build_head: str) -> None:
        super().__init__(
            f"control-plane database is at schema revision {database_revision}, newer than "
            f"this build's head {build_head}; it was migrated by a newer HarborRAG build. "
            f"Run that build, or downgrade the database to {build_head} with its migrations"
        )
        self.database_revision = database_revision
        self.build_head = build_head


class MigrationStoppedError(RuntimeError):
    """A migration's own check inside PostgreSQL stopped the upgrade.

    The operator changes something in the database, then applies the migrations again. The
    message holds only what the check raised. A database error's own text also quotes the
    statement and its parameters.

    Args:
        reason: Why the migration stopped, as it raised it.
        hint: What the operator does next, if the migration says.
    """

    def __init__(self, reason: str, hint: str | None) -> None:
        advice = f". {hint}" if hint else ""
        super().__init__(f"the migrations stopped: {reason}{advice}")


class HarborStorageError(RuntimeError):
    """Stable base exception. Provider details remain available through chaining.

    Args:
        message: Public message, without the provider's own text.
        context: Sanitized context of the failed operation.
        original: The provider's exception, when it is kept.
    """

    def __init__(
        self,
        message: str,
        *,
        context: StorageErrorContext,
        original: Exception | None = None,
    ) -> None:
        super().__init__(message)
        self.context = context
        self.original = original


class HarborStorageConfigurationError(HarborStorageError):
    """Raised when a storage operation fails because of configuration."""

    pass


class HarborStorageConnectionError(HarborStorageError, HarborUnavailableError):
    """A storage backend could not be reached or is unavailable; a retry may succeed."""

    pass


class HarborStorageAuthorizationError(HarborStorageError):
    """A storage operation HarborRAG or its backend does not allow."""

    pass


class HarborStorageCredentialsError(HarborStorageAuthorizationError, HarborUnavailableError):
    """A storage backend refused HarborRAG's own credentials.

    The store is unavailable to the caller, but a retry fails too until an operator fixes
    the credentials. A record of another tenant is a ``HarborStorageAuthorizationError``
    and never this error.
    """


class HarborStorageTimeoutError(HarborStorageError, HarborUnavailableError):
    """A storage operation ran out of time; a retry may succeed."""

    pass


class HarborStorageRateLimitError(HarborStorageError, HarborUnavailableError):
    """A storage backend answered too many requests; a later retry may succeed."""

    pass


class HarborStorageConflictError(HarborStorageError):
    """Raised when a storage operation fails because of conflict."""

    pass


class HarborStorageNotFoundError(HarborStorageError, StorageNotFoundError):
    """Raised when a storage operation fails because of not found."""

    pass


class HarborStorageAlreadyExistsError(HarborStorageError):
    """Raised when a storage operation fails because of already exists."""

    pass


class HarborStorageValidationError(HarborStorageError):
    """Raised when a storage operation fails because of validation."""

    pass


class HarborStorageCapabilityError(HarborStorageError):
    """Raised when a storage operation fails because of capability."""

    pass


class HarborStorageLeaseError(HarborStorageError):
    """Raised when a storage operation fails because of lease."""

    pass


class HarborStorageCheckpointConflictError(HarborStorageConflictError):
    """Raised when a storage operation fails because of checkpoint conflict."""

    pass


class HarborObjectTooLargeError(HarborStorageValidationError):
    """Raised when HarborRAG detects object too large."""

    pass


class HarborVectorDimensionError(HarborStorageValidationError):
    """Raised when HarborRAG detects vector dimension."""

    pass


class HarborUnsafeQueryError(HarborStorageValidationError):
    """Raised when HarborRAG detects unsafe query."""

    pass


class StorageFailure(StrEnum):
    """Kinds of backend failure an adapter translates a vendor error into."""

    UNAVAILABLE = "backend unavailable"
    TIMEOUT = "timed out"
    RATE_LIMITED = "rate limited"
    REJECTED = "request rejected"
    UNAUTHORIZED = "credentials refused"


_FAILURE_ERRORS: dict[StorageFailure, tuple[type[HarborStorageError], bool]] = {
    StorageFailure.UNAVAILABLE: (HarborStorageConnectionError, True),
    StorageFailure.TIMEOUT: (HarborStorageTimeoutError, True),
    StorageFailure.RATE_LIMITED: (HarborStorageRateLimitError, True),
    StorageFailure.REJECTED: (HarborStorageValidationError, False),
    StorageFailure.UNAUTHORIZED: (HarborStorageCredentialsError, False),
}


def storage_failure_error(
    failure: StorageFailure,
    context: StorageErrorContext,
    *,
    status_code: str | int | None = None,
) -> HarborStorageError:
    """Build the storage error for one kind of backend failure.

    The message names only the backend, operation and kind, never vendor text.

    Args:
        failure: What went wrong. Rejected requests and refused credentials are permanent.
        context: Context of the failed operation.
        status_code: Vendor status code, kept on the context for diagnostics.

    Returns:
        The error to raise from the vendor exception.
    """
    error_type, retryable = _FAILURE_ERRORS[failure]
    return error_type(
        f"{context.backend} {context.operation} failed: {failure.value}",
        context=replace(context, retryable=retryable, status_code=status_code),
    )
