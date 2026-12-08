"""Errors raised only at the runtime and Temporal boundary."""

from __future__ import annotations


class RuntimeConfigurationError(ValueError):
    """Raised when runtime configuration is internally inconsistent."""


class MissingOptionalDependencyError(RuntimeConfigurationError):
    """A requested runtime capability was not installed."""


class VectorIndexSchemaError(RuntimeConfigurationError):
    """The existing vector index does not match the configured vector schema.

    Raised while a run provisions its projection structures. Retrying cannot
    help, and the operator needs both dimensions to decide between changing the
    configuration and re-creating the index.
    """


class RuntimeConnectionError(ConnectionError):
    """Raised when the runtime cannot reach Temporal or a storage backend."""


class WorkflowSubmissionError(RuntimeError):
    """Raised when an ingestion workflow cannot be submitted."""


class WorkflowServiceUnavailableError(WorkflowSubmissionError):
    """The workflow service stayed unreachable through the client's retries.

    The client retries a start with one request ID that the service deduplicates, so
    a start any attempt delivered would have been answered. Callers treat it as never
    started: release the submission claim and let the outbox or the timeout decide.
    """


class WorkflowRunAlreadyStartedError(WorkflowSubmissionError):
    """Raised when the requested run ID is already in use.

    Separated from the general submission failure so transports can answer a
    reused run ID with "conflict" rather than reporting an upstream fault. Named
    distinctly from ``temporalio.exceptions.WorkflowAlreadyStartedError``, which
    it wraps, so both can be referenced in the same module.
    """


class WorkflowOperationError(RuntimeError):
    """Raised when a query, signal, update, or cancellation fails."""


class WorkflowNotFoundError(WorkflowOperationError):
    """Raised when the addressed ingestion run does not exist in Temporal.

    Separated from the general operation failure so transports can answer a
    missing run with "not found" instead of reporting an upstream fault.
    """


class WorkflowNotRunningError(WorkflowOperationError):
    """Raised when a control action addresses a run that has already finished.

    Temporal answers NOT_FOUND for signals sent to a closed execution, which
    is indistinguishable from a genuinely unknown run even though queries still
    succeed against it. This names the difference so operators are not sent
    looking for a run that plainly exists.
    """


class WorkerStartupError(RuntimeError):
    """Raised when a runtime worker cannot be constructed or started."""
