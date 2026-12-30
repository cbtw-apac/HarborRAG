"""The access decision of one protected request, and the scope that records it.

A transport opens ``access_decision`` once per request. The access service, retrieval and the
error handlers add notes to it, and on exit it emits one ``DecisionRecord``. A record carries
IDs and counts only, never grants, group IDs, queries or content. Recording never changes an
access answer: a note or telemetry call that fails is logged by error type and dropped.

Typical usage example:

    async with access_decision(telemetry, transport=Transport.HTTP):
        name_operation("search")
        response = await call_next(request)
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol

from harborrag_core.contracts.access import AccessOutcome, access_outcome
from harborrag_core.observability.log_events import log_event
from harborrag_core.schemas.ids import ApiKeyId, ProjectId, TenantId
from harborrag_core.security.access_rules import Narrowing
from harborrag_core.security.context import AccessContext
from harborrag_core.security.grants import CallerAccess, CallerKind

if TYPE_CHECKING:
    from harborrag_engine.security.access_service import DropReason

NO_OPERATION = "none"
"""Operation label of telemetry about work that ran outside a named operation."""

TELEMETRY_FAILED_EVENT = "access.telemetry_failed"
"""Event logged when a note or telemetry call fails; the access answer is unchanged."""

logger = logging.getLogger("harborrag.engine.security.decision")


class AccessDecision(StrEnum):
    """How a protected request was decided: an ``AccessOutcome``, or an invalid request.

    ``INVALID_REQUEST`` is a request refused for its arguments, or for a tool that is turned
    off. The caller's access was not the reason, and the request was not served either.
    """

    ALLOWED = AccessOutcome.ALLOWED.value
    UNAUTHENTICATED = AccessOutcome.UNAUTHENTICATED.value
    NOT_FOUND = AccessOutcome.NOT_FOUND.value
    FORBIDDEN = AccessOutcome.FORBIDDEN.value
    UNAVAILABLE = AccessOutcome.UNAVAILABLE.value
    TENANT_REQUIRED = AccessOutcome.TENANT_REQUIRED.value
    INVALID_REQUEST = "invalid_request"


class Transport(StrEnum):
    """The way a protected request reached HarborRAG."""

    HTTP = "http"
    MCP = "mcp"
    SDK = "sdk"


class ContextCache(StrEnum):
    """Whether a caller's access context came from the cache or the permission store."""

    HIT = "hit"
    MISS = "miss"


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    """The access decision of one protected request, with IDs and counts only.

    Attributes:
        transport: How the request arrived.
        operation: The operation the request ran.
        decision: How the request was decided.
        key_id: The key that was verified, or ``None`` when none was.
        caller_kind: Whether the key acts for a person or a service group.
        caller_id: The user, or the service group, the key acts for.
        tenant_id: The tenant an access check let the request reach, else ``None``.
        project_id: The one project an access check let the request narrow to, else ``None``.
        grants_count: Number of grants the caller holds.
        candidates_before_count: Search candidates given to the final check.
        candidates_after_count: Search candidates the final check kept.
        dropped: Read-only count of dropped candidates per reason that occurred.
        duration_seconds: Time from opening the scope to emitting the record.
    """

    transport: Transport
    operation: str
    decision: AccessDecision
    key_id: ApiKeyId | None
    caller_kind: CallerKind | None
    caller_id: str | None
    tenant_id: TenantId | None
    project_id: ProjectId | None
    grants_count: int
    candidates_before_count: int
    candidates_after_count: int
    dropped: Mapping[DropReason, int]
    duration_seconds: float


class AccessTelemetry(Protocol):
    """Metrics, logs and traces of access decisions.

    A method that raises is logged by error type and never reaches the request.
    """

    def caller_identified(self, key_id: ApiKeyId) -> None:
        """Count a request whose key was verified."""
        ...

    def record_decision(self, record: DecisionRecord) -> None:
        """Export the decision of one protected request."""
        ...

    def record_context_lookup(self, *, cache: ContextCache, seconds: float) -> None:
        """Time one lookup of a caller's access context."""
        ...


@dataclass(slots=True)
class _Notes:
    """What the open scope of one request has learned, shared by every task of it.

    ``closed`` is set once the request ended. A task that outlives its request still holds
    these notes, so ``_current_notes`` leaves closed ones out.
    """

    telemetry: AccessTelemetry
    transport: Transport
    operation: str | None
    started: float
    key_id: ApiKeyId | None = None
    caller_kind: CallerKind | None = None
    caller_id: str | None = None
    grants_count: int = 0
    tenant_id: TenantId | None = None
    project_id: ProjectId | None = None
    refusal: AccessDecision | None = None
    kept: int = 0
    dropped: Counter[DropReason] = field(default_factory=Counter)
    closed: bool = False

    @property
    def undecided(self) -> bool:
        """Whether nothing was refused, no caller is known and no tenant was reached."""
        return self.refusal is None and self.key_id is None and self.tenant_id is None

    def decision(self) -> AccessDecision:
        """Return the first refusal, else allowed once anything was decided, else unavailable."""
        if self.refusal is not None:
            return self.refusal
        return AccessDecision.UNAVAILABLE if self.undecided else AccessDecision.ALLOWED

    def record(self, operation: str) -> DecisionRecord:
        """Build the record of the request as it stands now."""
        return DecisionRecord(
            transport=self.transport,
            operation=operation,
            decision=self.decision(),
            key_id=self.key_id,
            caller_kind=self.caller_kind,
            caller_id=self.caller_id,
            tenant_id=self.tenant_id,
            project_id=self.project_id,
            grants_count=self.grants_count,
            candidates_before_count=self.kept + self.dropped.total(),
            candidates_after_count=self.kept,
            dropped=MappingProxyType(dict(self.dropped)),
            duration_seconds=time.perf_counter() - self.started,
        )


_open_notes: ContextVar[_Notes | None] = ContextVar("harborrag_access_decision", default=None)


def _current_notes() -> _Notes | None:
    """Return the notes of the open scope, or ``None`` outside one or after it closed."""
    notes = _open_notes.get()
    return None if notes is None or notes.closed else notes


@asynccontextmanager
async def access_decision(
    telemetry: AccessTelemetry, *, transport: Transport, operation: str | None = None
) -> AsyncIterator[None]:
    """Record the access decision of the request that runs inside the block.

    The outermost scope emits one record on exit, but only once an operation is named. A scope
    opened inside another adds only its operation, and only when none is named yet. An
    exception that leaves the block is noted as a refusal when it is an access error, then
    re-raised unchanged. A request cancelled before anything was decided, such as a client
    that hangs up during the key lookup, leaves no record. A task that outlives the scope adds
    nothing to it, and may open a scope of its own. A record the telemetry fails to take is
    logged and dropped.

    Args:
        telemetry: Where the record goes.
        transport: How the request arrived.
        operation: The operation the request runs, or ``None`` until ``name_operation`` names it.

    Yields:
        None: Control while the request runs.
    """
    outer = _current_notes()
    if outer is not None:
        if outer.operation is None:
            outer.operation = operation
        with _refusals_noted():
            yield
        return
    notes = _Notes(telemetry, transport, operation, started=time.perf_counter())
    token = _open_notes.set(notes)
    cancelled = False
    try:
        with _refusals_noted():
            yield
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        notes.closed = True
        _open_notes.reset(token)
        if notes.operation is not None and not (cancelled and notes.undecided):
            with _failures_logged(_Recording.DECISION):
                telemetry.record_decision(notes.record(notes.operation))


@contextmanager
def _refusals_noted() -> Iterator[None]:
    """Note an exception that leaves the block as a refusal, then let it propagate."""
    try:
        yield
    except BaseException as error:
        note_refusal(error)
        raise


class _Recording(StrEnum):
    """What a guarded call was recording, as its failure log names it."""

    CALLER = "caller"
    CONTEXT = "context"
    CONTEXT_LOOKUP = "context_lookup"
    FINAL_CHECK = "final_check"
    REFUSAL = "refusal"
    DECISION = "decision"


@contextmanager
def _failures_logged(recording: _Recording) -> Iterator[None]:
    """Log a failure to record by its error type only, then let the request carry on.

    Catches every ``Exception`` (BLE001) because a sink can fail in any way, and a failed
    recording must never change an access answer. The log itself may be the sink that
    failed, through a handler that raises, so a failure to log is dropped.
    """
    try:
        yield
    except Exception as error:  # noqa: BLE001
        with suppress(Exception):
            log_event(
                logger,
                TELEMETRY_FAILED_EVENT,
                level=logging.WARNING,
                recording_kind=recording.value,
                error_type=type(error).__name__,
            )


def name_operation(operation: str) -> None:
    """Name the operation of the open scope, so that the scope emits a record.

    Does nothing outside a scope.

    Args:
        operation: The operation the request runs, such as a route or tool name.
    """
    notes = _current_notes()
    if notes is not None:
        notes.operation = operation


def note_caller(access: CallerAccess) -> None:
    """Note the caller whose key was verified for the request.

    The scope keeps the first caller it sees and reports its key to the telemetry once. Does
    nothing outside a scope, and never raises.

    Args:
        access: The caller the key acts for.
    """
    notes = _current_notes()
    if notes is None or notes.key_id is not None:
        return
    with _failures_logged(_Recording.CALLER):
        notes.key_id = access.key_id
        notes.caller_kind = access.caller.kind
        notes.caller_id = str(access.caller.id)
        notes.grants_count = len(access.grants)
        notes.telemetry.caller_identified(access.key_id)


def note_context(context: AccessContext, narrowing: Narrowing) -> None:
    """Note the tenant and project an access check let the request reach.

    A check that names no project keeps the one noted before, because an open stream checks
    its key again without the request's own narrowing.

    Does nothing outside a scope, and never raises.

    Args:
        context: The context the access check built.
        narrowing: The projects and sources the request named.
    """
    notes = _current_notes()
    if notes is None:
        return
    with _failures_logged(_Recording.CONTEXT):
        notes.tenant_id = context.tenant_id
        if narrowing.project_ids:
            notes.project_id = _single_project(narrowing)


def note_final_check(*, kept: int, dropped: Mapping[DropReason, int]) -> None:
    """Add the candidates one final check kept and dropped to the request's counts.

    Does nothing outside a scope, and never raises.

    Args:
        kept: Candidates the final check kept.
        dropped: Candidates it dropped, per reason.
    """
    notes = _current_notes()
    if notes is None:
        return
    with _failures_logged(_Recording.FINAL_CHECK):
        notes.kept += kept
        notes.dropped.update(dropped)


def report_context_lookup(
    telemetry: AccessTelemetry, *, cache: ContextCache, seconds: float
) -> None:
    """Time one lookup of a caller's access context into ``telemetry``.

    Works with or without an open scope, and never raises, so a failing sink cannot
    change the lookup's answer.

    Args:
        telemetry: Where the lookup is timed.
        cache: Whether the cache served the context.
        seconds: How long the lookup took.
    """
    with _failures_logged(_Recording.CONTEXT_LOOKUP):
        telemetry.record_context_lookup(cache=cache, seconds=seconds)


def note_refusal(error: BaseException) -> None:
    """Note ``error`` as the request's refusal when it is an access error.

    The first refusal noted decides. Any other error leaves the decision as it is. So does a
    not-found error once an access check let the request through: it names something the
    request looked for, such as a chat session, and the access check notes its own with
    ``note_check_refusal``. Does nothing outside a scope, and never raises, so the request's
    own error always propagates.

    Args:
        error: The error the request failed with.
    """
    notes = _current_notes()
    if notes is None:
        return
    with _failures_logged(_Recording.REFUSAL):
        outcome = access_outcome(error)
        if outcome is not AccessOutcome.NOT_FOUND or notes.tenant_id is None:
            _refuse(notes, outcome)


def note_check_refusal(error: BaseException) -> None:
    """Note the refusal of an access check itself, a later and narrower one included.

    A check that ends in any other error decided nothing, so it is noted as unavailable and
    never as allowed. Does nothing outside a scope, and never raises.

    Args:
        error: The error the access check raised.
    """
    notes = _current_notes()
    if notes is None:
        return
    with _failures_logged(_Recording.REFUSAL):
        _refuse(notes, access_outcome(error) or AccessOutcome.UNAVAILABLE)


def note_check_cancelled() -> None:
    """Note that the request's access check was cancelled before it decided.

    Its caller is known by then, so such a request is recorded, as unavailable and never as
    allowed. One cancelled during its key lookup leaves no record. A later check, such as an
    open stream's, leaves the decision of a request that an earlier one let through. Does
    nothing outside a scope.
    """
    notes = _current_notes()
    if notes is not None and notes.tenant_id is None:
        _refuse(notes, AccessOutcome.UNAVAILABLE)


def note_invalid_request() -> None:
    """Note that the request was refused for its arguments, or for a tool that is turned off.

    An access refusal noted before it stands. Does nothing outside a scope.
    """
    notes = _current_notes()
    if notes is not None and notes.refusal is None:
        notes.refusal = AccessDecision.INVALID_REQUEST


def _refuse(notes: _Notes, outcome: AccessOutcome | None) -> None:
    """Keep ``outcome`` as the request's refusal, unless one was noted before."""
    if outcome is not None and notes.refusal is None:
        notes.refusal = AccessDecision(outcome.value)


def current_operation() -> str | None:
    """Return the operation of the open scope, or ``None`` outside a scope or before naming."""
    notes = _current_notes()
    return None if notes is None else notes.operation


def _single_project(narrowing: Narrowing) -> ProjectId | None:
    """Return the project ``narrowing`` names when it names exactly one, else ``None``."""
    if len(narrowing.project_ids) != 1:
        return None
    [project_id] = narrowing.project_ids
    return project_id
