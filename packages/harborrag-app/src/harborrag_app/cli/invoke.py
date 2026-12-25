"""Run one operation for a CLI command and report it as the HTTP route would.

Commands parse arguments and operations decide; this module holds no business rules. The
in-process server's log is held back until the operation succeeds, so a failure's stderr
is its error report alone. A result that cannot be printed after the operation ran is
reported as that, never as the operation failing.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, NoReturn, cast
from uuid import uuid4

import click
import typer
from pydantic import ValidationError

from harborrag_app.cli.environment import refuse_checkout_write
from harborrag_app.cli.exit_codes import INTERRUPTED, exit_code_for
from harborrag_app.cli.globals import Globals
from harborrag_app.cli.local_mode import cli_scope
from harborrag_app.cli.output import print_body, print_error
from harborrag_app.cli.tenant_guard import confirm_tenant_write
from harborrag_app.operations.errors import ErrorBody, error_body
from harborrag_app.operations.local import LocalOperations
from harborrag_app.operations.results import Accepted, Saved, Tagged
from harborrag_app.operations.scope import Scope
from harborrag_core.contracts.errors import (
    HarborConfigurationError,
    HarborUnavailableError,
    HarborValidationError,
)
from harborrag_core.domain.validation import require_tenant_id
from harborrag_core.models.errors import HarborModelError
from harborrag_core.observability.process_logging import (
    LEVEL_ENV_VAR,
    ROOT_LOGGER_NAME,
    _ManagedStreamHandler,
)
from harborrag_runtime.application import AppResponse, BaseAppService
from harborrag_runtime.application.composition.selection import runtime_app_service
from harborrag_runtime.application.errors import validation_error_detail

if TYPE_CHECKING:
    from harborrag_runtime.application.composition.service import AppService
    from harborrag_runtime.config.settings import RuntimeSettings

type OperationCall = Callable[[LocalOperations, Scope], Awaitable[object]]

logger = logging.getLogger("harborrag.app.cli.invoke")

CONTROL_PLANE_NOT_READY = (
    "Control plane is not ready. Refusing to run against a database whose schema may be "
    "stale; run 'harborrag doctor' for diagnostics."
)
RESULT_NOT_PRINTED = "The operation succeeded, but its result could not be printed"
DEBUG_HINT = " (set HARBORRAG_LOG_LEVEL=DEBUG for details)"
_CLICK_OUTCOMES = (click.ClickException, click.exceptions.Exit, click.exceptions.Abort)
_OPERATOR_ERRORS = (HarborConfigurationError, HarborModelError)
"""Errors HTTP hides whose own text tells the CLI's operator which setting or key to fix."""


@dataclass(frozen=True, slots=True)
class Outcome:
    """A command's result whose exit code depends on it, such as a followed run that failed.

    Attributes:
        body: Printed as the operation's body, or ``None`` when the command has shown it.
        exit_code: Code to exit with once ``body`` is printed.
    """

    body: object
    exit_code: int


def current_trace_id() -> str:
    """Return the trace id of the running invocation, as its error report prints it.

    Returns:
        The id ``run_operation`` minted, for an operation that records one with its result.

    Raises:
        LookupError: Called outside ``run_operation``.
    """
    return _TRACE_ID.get()


def release_held_logs() -> None:
    """Print the log records held back so far, and let later ones through as they happen.

    For a command that keeps working after its operation succeeded, such as following a run:
    its warnings show while it runs instead of at the end. Outside ``run_operation``, or with
    ``HARBORRAG_LOG_LEVEL`` set, nothing is held and this does nothing.
    """
    hold = _HOLD.get()
    if hold is not None:
        hold.release()


class ReportedError(Exception):
    """A failure the command has worded itself, such as one after its write was committed.

    ``run_operation`` prints ``error`` as it is, with its status's exit code. The exception's
    own message is only the public error code.

    Args:
        error: The failure as the command reports it.
    """

    def __init__(self, error: ErrorBody) -> None:
        super().__init__(error.code)
        self.error = error


class LocalSetupError(Exception):
    """The local application service could not be built or is not ready to use.

    The exception's message names only the cause's type; the cause itself is kept for
    classification.

    Args:
        cause: What failed: settings validation, composition or the readiness check.
    """

    def __init__(self, cause: Exception) -> None:
        super().__init__(type(cause).__name__)
        self.cause = cause


def run_operation(
    operation_id: str | None, call: OperationCall, *, globals: Globals, write: bool = False
) -> NoReturn:
    """Run one operation, print its body or its error, and exit with the spec's code.

    Args:
        operation_id: Key of ``OPERATIONS``, which picks the response model the body prints
            with; ``None`` for a CLI-only command, whose body prints as it is.
        call: Calls the operation with the local operations and the CLI's scope; an
            ``Outcome`` it returns names the exit code.
        globals: The invocation's resolved global options.
        write: The operation writes, so the checkout refusal and the new-tenant question run.

    Raises:
        typer.Exit: Always: ``0`` after the body, or the code an ``Outcome`` names; else the
            code of the failure's status; ``130`` on Ctrl-C.
        click.UsageError: A write into a tenant with no data, without a terminal or ``--yes``.
        click.exceptions.Abort: The user declined that write at the question; Click exits 1.
    """
    _execute(
        operation_id, lambda: _run(call, globals=globals, write=write), globals=globals, write=write
    )


def run_standalone(
    call: Callable[[], Coroutine[Any, Any, object]], *, globals: Globals, tenant_scoped: bool = True
) -> NoReturn:
    """Run a CLI-only command that needs no application service, and report it like an operation.

    The body prints as it is, and a failure is the error envelope with its status's exit code,
    exactly as for ``run_operation``.

    Args:
        call: Does the work and returns the body, or raises ``ReportedError``.
        globals: The invocation's resolved global options.
        tenant_scoped: Whether the command uses the resolved tenant.

    Raises:
        typer.Exit: Always: ``0`` after the body, else the failure's exit code; ``130`` on Ctrl-C.
    """
    _execute(None, call, globals=globals, write=False, tenant_scoped=tenant_scoped)


def _execute(
    operation_id: str | None,
    work: Callable[[], Coroutine[Any, Any, object]],
    *,
    globals: Globals,
    write: bool,
    tenant_scoped: bool = True,
) -> NoReturn:
    """Run ``work`` on an event loop, print its body or its error, and exit."""
    trace_id = uuid4().hex
    _TRACE_ID.set(trace_id)
    if write:
        refuse_checkout_write()
    with _held_logs():
        try:
            if tenant_scoped:
                _check_tenant(globals.tenant)
            result = asyncio.run(work())
        except KeyboardInterrupt:
            raise typer.Exit(INTERRUPTED) from None
        except _CLICK_OUTCOMES:
            raise
        except Exception as exc:  # noqa: BLE001 - the CLI's one error boundary, as HTTP's handlers
            error = _reported(exc)
            logger.debug("%s failed trace_id=%s", operation_id, trace_id, exc_info=exc)
            print_error(error, output=globals.output, trace_id=trace_id)
            raise typer.Exit(exit_code_for(error.status)) from None
        if not (isinstance(result, Outcome) and result.body is None):
            _print_result(operation_id, result, globals=globals, trace_id=trace_id)
    raise typer.Exit(result.exit_code if isinstance(result, Outcome) else 0)


def _check_tenant(tenant: str) -> None:
    """Refuse a tenant that fails the core tenant ID rule, before any work runs.

    The tenant may come from ``--tenant``, the environment, a profile or the stack's env
    file. A NUL from a profile is then the caller's error, reported as a validation error,
    never a store that reads as down.

    Args:
        tenant: The invocation's resolved tenant.

    Raises:
        HarborValidationError: ``tenant`` is empty, holds whitespace or an invisible or
            control character, is ``*`` or is longer than 128 characters;
            ``details["field"]`` is ``tenant_id``.
    """
    try:
        require_tenant_id(tenant)
    except ValueError as error:
        raise HarborValidationError(str(error), {"field": "tenant_id"}) from None


def _print_result(
    operation_id: str | None, result: object, *, globals: Globals, trace_id: str
) -> None:
    """Print a successful result, reporting a failure here as the print failing.

    The operation has already run, and a write is committed, so the error says so instead of
    reporting the operation as failed.

    Args:
        operation_id: Key of ``OPERATIONS`` that picks the response model, or ``None``.
        result: What the operation returned.
        globals: The invocation's resolved global options.
        trace_id: The invocation's trace id, printed with an error.

    Raises:
        typer.Exit: ``1`` when the result could not be printed.
    """
    try:
        print_body(operation_id, _unwrapped(result), output=globals.output)
    except Exception as exc:  # noqa: BLE001 - after the operation: report the print, not the work
        logger.debug("%s result not printed trace_id=%s", operation_id, trace_id, exc_info=exc)
        error = ErrorBody(500, "internal_error", RESULT_NOT_PRINTED, None)
        print_error(error, output=globals.output, trace_id=trace_id)
        raise typer.Exit(exit_code_for(error.status)) from None


@asynccontextmanager
async def local_operations(
    *, settings: RuntimeSettings | None = None
) -> AsyncIterator[LocalOperations]:
    """Build the application service, and close it once the caller is done.

    Args:
        settings: Validated settings to share with other parts of the command.
            By default runtime composition reads the environment.

    Yields:
        LocalOperations: The operations, run in this process over that service.

    Raises:
        LocalSetupError: Settings, composition or the control-plane readiness check failed;
            its ``cause`` is a ``HarborUnavailableError`` when the control plane is not ready.
    """
    try:
        factory = (
            runtime_app_service
            if settings is None
            else partial(runtime_app_service, settings=settings)
        )
        service = await build_service(factory)
    except Exception as exc:
        raise LocalSetupError(exc) from exc
    try:
        if control_plane_failure(service) is not None:
            raise LocalSetupError(HarborUnavailableError(CONTROL_PLANE_NOT_READY))
        yield LocalOperations(cast("AppService", service))
    finally:
        await close(service)


def setup_error(cause: Exception) -> ErrorBody:
    """Map a failed local setup to ``error_body``'s status and code, with an actionable message.

    The setup reads only the operator's own configuration, so its message can say what to
    fix. A settings ``ValidationError`` prints as ``loc: msg`` pairs without input values,
    and one of ``_OPERATOR_ERRORS`` as its message. Anything else prints the usual message
    plus a hint to rerun with ``HARBORRAG_LOG_LEVEL=DEBUG``. The CLI also reports one of
    ``_OPERATOR_ERRORS`` raised later, such as the access database setting the first chat
    reads, through this function.

    Args:
        cause: The exception that stopped the setup or the operation.

    Returns:
        The error to print.
    """
    body = error_body(cause)
    if isinstance(cause, ValidationError):
        return replace(body, message=validation_error_detail(cause))
    if isinstance(cause, _OPERATOR_ERRORS):
        return replace(body, message=str(cause) or type(cause).__name__)
    return replace(body, message=f"{body.message}{DEBUG_HINT}")


async def build_service(factory: Callable[[], BaseAppService]) -> BaseAppService:
    """Compose the application service in a worker thread.

    Composition runs migrations and a database probe that drive their own event loops.

    Args:
        factory: Builds the service; the commands pass ``runtime_app_service``.

    Returns:
        The composed service; the caller closes it with ``close``.
    """
    logger.debug("Building the runtime application service")
    return await asyncio.to_thread(factory)


def control_plane_failure(service: BaseAppService) -> AppResponse | None:
    """Return a failure response when the control plane is unusable, else ``None``.

    Composition boots degraded when migrations fail, so a command would otherwise fail
    late with an opaque error such as a missing column. A service that cannot report its
    health is not evidence of a broken control plane, so that counts as ready.
    """
    try:
        health = service.health()
    except Exception:  # noqa: BLE001 - a health report that fails is not a broken control plane
        logger.debug("Control-plane readiness check unavailable", exc_info=True)
        return None
    if health.ok:
        return None
    logger.error("Control-plane readiness check failed: %s", _control_db_error(health))
    return AppResponse(
        ok=False, data={"error_type": "ControlPlaneUnavailable"}, error=CONTROL_PLANE_NOT_READY
    )


async def close(service: BaseAppService) -> None:
    """Close the service; a failure is logged, never raised over the printed result."""
    aclose = getattr(service, "aclose", None)
    if aclose is None:
        return
    try:
        result = aclose()
        if inspect.isawaitable(result):
            await result
    except Exception:  # noqa: BLE001 - a failed close never hides the printed result
        logger.warning(
            "Closing the application service failed", exc_info=logger.isEnabledFor(logging.DEBUG)
        )


async def _run(call: OperationCall, *, globals: Globals, write: bool) -> object:
    """Open the operations, ask about a new tenant before a write, and call the operation."""
    async with local_operations() as operations:
        if write:
            await confirm_tenant_write(
                operations, globals.tenant, yes=globals.yes, interactive=sys.stdin.isatty()
            )
        return await call(operations, cli_scope(globals.tenant))


def _reported(exc: Exception) -> ErrorBody:
    """Return the error to print for a failed invocation.

    One of ``_OPERATOR_ERRORS`` prints its message, as a failed setup does, instead of the
    opaque internal error. The access database setting that the first chat reads is one such
    error.
    """
    if isinstance(exc, ReportedError):
        return exc.error
    if isinstance(exc, LocalSetupError):
        return setup_error(exc.cause)
    if isinstance(exc, _OPERATOR_ERRORS):
        return setup_error(exc)
    return error_body(exc)


def _unwrapped(result: object) -> object:
    """Return the body of a ``Tagged``, ``Saved``, ``Accepted`` or ``Outcome`` result.

    Any other result is returned as it is.
    """
    if isinstance(result, Tagged | Saved | Accepted | Outcome):
        return result.body
    return result


class _HeldRecords(logging.Filter):
    """Keep the records a handler would print, and print none of them."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def filter(self, record: logging.LogRecord) -> bool:
        self.records.append(record)
        return False


type _Held = list[tuple[logging.Handler, _HeldRecords]]


class _LogHold:
    """Records held back from the CLI's stream handlers until they are released or dropped.

    Args:
        handlers: Handlers to hold records back from; none holds nothing.
    """

    def __init__(self, handlers: list[logging.Handler]) -> None:
        self._held: _Held = [(handler, _HeldRecords()) for handler in handlers]
        for handler, records in self._held:
            handler.addFilter(records)

    def stop(self) -> _Held:
        """Let records through again; return the ones held so far, with their handler."""
        held, self._held = self._held, []
        for handler, records in held:
            handler.removeFilter(records)
        return held

    def release(self) -> None:
        """Print the records held so far, then let records through as they happen."""
        _replay(self.stop())


_TRACE_ID: ContextVar[str] = ContextVar("harborrag_cli_trace_id")
_HOLD: ContextVar[_LogHold | None] = ContextVar("harborrag_cli_log_hold", default=None)


@contextmanager
def _held_logs() -> Iterator[None]:
    """Hold back the CLI's log output; print it when the block succeeds, drop it otherwise.

    The error envelope, or the one error line, is the whole report of a failure, as over
    HTTP, where the server's log stays with the server. ``HARBORRAG_LOG_LEVEL`` turns the
    hold off, so ``DEBUG`` shows the failure's cause and traceback as they happen.
    ``release_held_logs`` ends the hold early for the rest of the block.
    """
    hold = _LogHold([] if LEVEL_ENV_VAR in os.environ else _cli_log_handlers())
    token = _HOLD.set(hold)
    try:
        yield
    finally:
        _HOLD.reset(token)
        held = hold.stop()
    _replay(held)


def _replay(held: _Held) -> None:
    """Print held records through the handler that held each one."""
    for handler, records in held:
        for record in records.records:
            handler.handle(record)


def _cli_log_handlers() -> list[logging.Handler]:
    """Return the stream handler the CLI's logging configuration installed, if any."""
    return [
        handler
        for handler in logging.getLogger(ROOT_LOGGER_NAME).handlers
        if isinstance(handler, _ManagedStreamHandler)
    ]


def _control_db_error(health: AppResponse) -> str:
    """Dig the control-plane error out of the health envelope, if it carries one."""
    diagnostics = health.data.get("diagnostics")
    if isinstance(diagnostics, dict):
        runtime = diagnostics.get("runtime")
        if isinstance(runtime, dict):
            control_db = runtime.get("control_db")
            if isinstance(control_db, dict):
                error = control_db.get("error")
                if isinstance(error, str) and error:
                    return error
    return health.error or "runtime not ready"
