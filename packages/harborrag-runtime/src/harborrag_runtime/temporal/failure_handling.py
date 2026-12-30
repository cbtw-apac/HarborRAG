"""Failure summaries that are safe to persist in Temporal history."""

from __future__ import annotations

from temporalio.exceptions import (
    ApplicationError,
    CancelledError,
    TerminatedError,
    TimeoutError,
)

from harborrag_core.ingestion import SafeFailure
from harborrag_core.ingestion.failure_details import DESTINATION_BLOCKED, public_failure_detail

_MAX_CAUSE_DEPTH = 16
_DETAIL_KEY = "harborrag.safe_detail.v1"


def _cause_or_self(error: BaseException) -> BaseException:
    """Unwrap one Temporal activity or child workflow failure."""
    cause = getattr(error, "cause", None)
    return cause if isinstance(cause, BaseException) else error


def durable_failure(error: BaseException) -> tuple[str, str]:
    """Return a stable type and non-sensitive operator message."""
    failure = _cause_or_self(error)
    declared_type = getattr(failure, "type", None)
    failure_type = (
        declared_type
        if isinstance(declared_type, str) and declared_type.strip()
        else type(failure).__name__
    )
    return (
        failure_type,
        "operation failed; inspect restricted worker logs using workflow identifiers",
    )


def terminal_failure_code(error: BaseException) -> str:
    """Return a safe code for the root of a Temporal failure chain.

    Walks ``.cause`` through workflow, child-workflow and activity wrappers and
    returns the first ``ApplicationError.type``. Messages are never read: they
    may carry third-party text.
    """
    current: BaseException | None = error
    for _ in range(_MAX_CAUSE_DEPTH):
        if current is None:
            break
        if isinstance(current, ApplicationError):
            declared = current.type
            if isinstance(declared, str) and declared.strip():
                return declared
            return "unknown"
        if isinstance(current, TimeoutError):
            return "timeout"
        if isinstance(current, TerminatedError):
            return "terminated"
        if isinstance(current, CancelledError):
            return "cancelled"
        cause = getattr(current, "cause", None)
        current = cause if isinstance(cause, BaseException) else None
    return "unknown"


def activity_failure_details(failure: SafeFailure, skip_reason: object) -> tuple[object, ...]:
    """Keep the original skip string and tag any operator guidance separately."""
    reasons = (skip_reason,) if isinstance(skip_reason, str) and skip_reason.strip() else ()
    detail = public_failure_detail(failure.code, failure.detail)
    if detail is None:
        return reasons
    return (*reasons, {_DETAIL_KEY: detail})


def durable_skip_reason(error: BaseException) -> str | None:
    """Return the skip reason an activity attached to its failure, if any."""
    failure = _cause_or_self(error)
    details = failure.details if isinstance(failure, ApplicationError) else ()
    if details and isinstance(details[0], str) and details[0].strip():
        return details[0]
    return None


def durable_safe_detail(error: BaseException) -> str | None:
    """Read only approved guidance from a blocked-destination activity.

    Earlier workers used an empty skip string followed by the guidance. Accept
    that pair only when the message matches the destination policy exactly.
    """
    failure = _cause_or_self(error)
    if not isinstance(failure, ApplicationError) or failure.type != DESTINATION_BLOCKED:
        return None
    match failure.details:
        case [dict() as payload] | [str(), dict() as payload] if payload.keys() == {_DETAIL_KEY}:
            return public_failure_detail(failure.type, payload[_DETAIL_KEY])
        case ["", str() as detail]:
            return public_failure_detail(failure.type, detail)
    return None
