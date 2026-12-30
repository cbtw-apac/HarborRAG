"""``harborrag acl canary-reset``, which resets a dev stack's ACL test tenants.

The reset's raw keys go only to a keys file of mode 0600, replaced atomically, and the
command prints the tenants, the counts, the file's path and the snapshot digest. A reset
that fails before replacement preserves the old keys file. A directory sync failure
after replacement leaves the new file visible. The guard, the source
folders and the destination, including that this user can write them, are all checked
before the stack's stores are opened. Once they are open, a failure also prints the
warnings logged until then, which name a key left live or a store that did not close.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated

import typer
from pydantic import SecretStr

from harborrag_app.cli import invoke
from harborrag_app.cli.acl_canary_files import check_canary_folder
from harborrag_app.cli.acl_canary_sink import OperationsSourceSink
from harborrag_app.cli.commands.auth_keys import (
    _make_private_directories,
    _sync_directory,
    _write_and_close,
    runtime_settings,
)
from harborrag_app.cli.environment import refuse_checkout_write
from harborrag_app.cli.globals import (
    ConfigOption,
    OutputOption,
    ProfileOption,
    YesOption,
    current_globals,
)
from harborrag_app.cli.invoke import (
    DEBUG_HINT,
    ReportedError,
    release_held_logs,
    run_standalone,
    setup_error,
)
from harborrag_app.cli.local_mode import os_user_name
from harborrag_app.cli.project import invocation_path
from harborrag_app.cli.typer_app import new_typer
from harborrag_app.operations.errors import ErrorBody, error_body
from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import (
    CanaryRefusal,
    CanaryResetRefusedError,
    HarborConfigurationError,
    HarborError,
)
from harborrag_core.security.canary_corpus import CANARY_CORPUS
from harborrag_engine.security import MAX_LIFETIME, check_reset_allowed
from harborrag_runtime.config.checkout import (
    LOCAL_SOURCE_PATH,
    LOCAL_SOURCE_ROOT,
    checkout_local_source_dir,
)

if TYPE_CHECKING:
    from harborrag_engine.security import CanaryResetResult
    from harborrag_runtime.config.settings import RuntimeSettings
    from harborrag_runtime.security.access_operations import CanaryResetOutcome

DEFAULT_KEYS_PATH = Path(".harborrag/acl-canary/keys.json")
"""Where the keys file goes by default, relative to the checkout or project root."""
KEYS_FILE_VERSION = 1
"""Version of the keys file's layout."""
_TEMPORARY_PREFIX = ".keys-"
_WRITE_CHECK_PREFIX = ".keys-write-check-"
_RERUN = "harborrag acl canary-reset --yes"
_ENVIRONMENT_VARIABLE = "HARBORRAG_ENV"
_WROTE_NOTHING = frozenset(
    {CanaryRefusal.NOT_DEV, CanaryRefusal.NOT_A_TEST_TENANT, CanaryRefusal.FOREIGN_SOURCE}
)
"""Refusals the guard makes before the reset writes anything."""

app = new_typer(no_args_is_help=True, help="Reset the ACL test tenants on a development stack.")

KeysOutOption = Annotated[
    Path | None,
    typer.Option(
        "--keys-out",
        metavar="PATH",
        callback=invocation_path(),
        help=(
            "File the new raw keys go to, mode 0600, replacing it; default "
            ".harborrag/acl-canary/keys.json under the checkout."
        ),
    ),
]


@app.command("canary-reset")
def canary_reset(
    *,
    keys_out: KeysOutOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Reset the ACL test tenants of the dev stack and write their new keys to a file.

    --yes is required: the reset revokes every key of the test tenants. HARBORRAG_ENV
    must name dev, exported or in env/.env.api. HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE
    must point to a private file naming the same database as HARBORRAG_CONTROL_DB_URL.
    Users and groups a test added stay. Prints
    the tenants, the counts, the keys file and the snapshot digest. The raw keys go only
    to the keys file. Ctrl-C exits 130 and writes no keys file.
    """
    if not yes:
        raise typer.BadParameter(
            "required: the reset revokes every key of the ACL test tenants", param_hint="'--yes'"
        )
    resolved = current_globals(tenant=None, output=output, profile=profile, config=config, yes=yes)
    root = Path.cwd()
    destination = keys_out if keys_out is not None else root / DEFAULT_KEYS_PATH
    worker_root = _worker_root()
    host_root = _host_root(root)
    refuse_checkout_write()

    async def call() -> object:
        from harborrag_runtime.composition.access import (
            CONTROL_DB_VARIABLE,
            validate_canary_database,
        )

        settings = runtime_settings()
        _require_named_environment(settings)
        tenants = [tenant.tenant_id for tenant in CANARY_CORPUS.tenants]
        check_reset_allowed(CANARY_CORPUS, tenants, environment=settings.env)
        validate_canary_database(settings, stack_dsn=os.environ.get(CONTROL_DB_VARIABLE, ""))
        await asyncio.to_thread(check_canary_folder, host_root)
        check_keys_destination(destination)
        started = utc_now()
        async with invoke.local_operations(settings=settings) as operations:
            sink = OperationsSourceSink(operations, host_root=host_root, worker_root=worker_root)
            try:
                await sink.check_held_sources()
                outcome = await _reset(settings, sink, destination)
                _write_new_keys(destination, _keys_payload(outcome.result, settings.env, started))
                _report_unclosed_stores(outcome.unclosed, destination)
            except Exception:
                release_held_logs()
                raise
        return _summary(outcome.result, destination)

    run_standalone(call, globals=resolved, tenant_scoped=False)


def check_keys_destination(path: Path) -> None:
    """Refuse a keys file destination the reset could not write, before the reset runs.

    An existing regular file is accepted, since every reset after the first replaces it.
    A directory, a link or any other file type is refused. A missing parent directory is
    created owner-only, and one that other users can write to is refused. A file is
    created in the parent and removed again, to prove this user can write there before
    any key is revoked. Nothing is created or truncated at ``path`` itself.

    Args:
        path: Where the keys file goes.

    Raises:
        typer.BadParameter: The destination cannot take the keys file.
    """
    hint = "'--keys-out'"
    if os.path.lexists(path) and not stat.S_ISREG(path.lstat().st_mode):
        raise typer.BadParameter(f"{path} exists and is not a regular file", param_hint=hint)
    parent = path.parent.resolve()
    if not parent.exists():
        try:
            _make_private_directories(parent)
        except OSError as error:
            raise typer.BadParameter(
                f"cannot create {parent}: {type(error).__name__}", param_hint=hint
            ) from None
    elif not parent.is_dir():
        raise typer.BadParameter(f"{parent} is not a directory", param_hint=hint)
    if parent.stat().st_mode & stat.S_IWOTH:
        raise typer.BadParameter(
            f"{parent} is world-writable; use a private directory", param_hint=hint
        )
    try:
        descriptor, probe = tempfile.mkstemp(dir=parent, prefix=_WRITE_CHECK_PREFIX)
        os.close(descriptor)
        os.unlink(probe)
    except OSError as error:
        raise typer.BadParameter(
            f"cannot write a file in {parent} ({type(error).__name__}: "
            f"{error.strerror or 'no reason given'})",
            param_hint=hint,
        ) from None


class KeysDurabilityError(OSError):
    """The replacement is visible but the directory could not be synced."""


def write_keys_file(path: Path, payload: Mapping[str, object]) -> None:
    """Replace ``path`` with ``payload`` as owner-only JSON, in one atomic step.

    The JSON goes to a new owner-only file beside ``path``, which is synced and then
    renamed over ``path``, and the directory is synced after. ``SecretStr`` values are
    revealed here and nowhere else. A failure before the rename leaves the previous file
    intact. A missing parent directory is created owner-only.

    Args:
        path: The keys file to replace or create.
        payload: What the file holds. Each ``SecretStr`` value is written as its secret.

    Raises:
        KeysDurabilityError: The new file is visible but the directory sync failed.
        OSError: The file could not be created or replaced.
    """
    parent = path.parent
    _make_private_directories(parent)
    text = json.dumps(dict(payload), indent=2, default=_revealed) + "\n"
    descriptor, temporary = tempfile.mkstemp(dir=parent, prefix=_TEMPORARY_PREFIX, suffix=".json")
    try:
        _write_and_close(descriptor, text)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    try:
        _sync_directory(parent)
    except OSError as error:
        raise KeysDurabilityError from error


async def _reset(
    settings: RuntimeSettings, sink: OperationsSourceSink, destination: Path
) -> CanaryResetOutcome:
    """Run the reset, saying what a failure after a write means for the keys."""
    from harborrag_runtime.security import access_operations

    try:
        return await access_operations.reset_canary(
            settings, sink, operator=f"canary-reset:cli:{os_user_name()}"
        )
    except Exception as failure:
        if _wrote_nothing(failure):
            raise
        raise ReportedError(_failed_reset(failure, destination)) from failure


def _wrote_nothing(failure: Exception) -> bool:
    """Tell whether the guard refused the reset before any write, so every key holds.

    Only the guard's own refusals say where they were raised. Any other failure, a
    configuration error included, may come after a tenant's old keys were revoked.
    """
    return isinstance(failure, CanaryResetRefusedError) and failure.reason in _WROTE_NOTHING


def _failed_reset(failure: Exception, destination: Path) -> ErrorBody:
    """Return the failure's error, adding what it means for the keys and what to do.

    A failed reset revokes every key it issued. When some could not be revoked, the
    engine's note says how many, and the message gives that note instead. A note that
    closing the access stores failed as well comes after it, and any other note is left
    out. Either way the old keys file may hold revoked keys, so the message says to reset
    again. The status, code and details stay the failure's own. A configuration error
    keeps its own message, as a failed setup prints it.
    """
    from harborrag_engine.security.canary_reset import UNREVOKED_KEYS_NOTE
    from harborrag_runtime.security.access_operations import UNCLOSED_STORES_NOTE

    body = _failure_body(failure)
    notes = [str(note).rstrip(".") for note in getattr(failure, "__notes__", ())]
    unclosed = [note for note in notes if note.startswith(UNCLOSED_STORES_NOTE)]
    unrevoked = [note for note in notes if UNREVOKED_KEYS_NOTE in note]
    revoked = "; ".join(unrevoked) if unrevoked else "every key it issued is revoked"
    also = "".join(f"; {note}" for note in unclosed)
    message = (
        f"{body.message.rstrip('.')}. The reset failed, and {revoked}{also}. {destination} "
        f"was left as it was, and its keys may have been revoked. Run `{_RERUN}` again."
    )
    return replace(body, message=message)


def _failure_body(failure: Exception) -> ErrorBody:
    """Return the error a failure prints, before the advice about keys is added."""
    if isinstance(failure, HarborConfigurationError):
        return setup_error(failure)
    body = error_body(failure)
    if isinstance(failure, HarborError):
        return body
    return replace(body, message=f"{body.message.rstrip('.')}{DEBUG_HINT}")


def _require_named_environment(settings: RuntimeSettings) -> None:
    """Refuse the reset unless ``HARBORRAG_ENV`` was named, so no default passes.

    The settings fall back to ``dev`` when nothing names the environment. The dev stack's
    ``env/.env.api`` names it, so a missing value means the CLI is not reading that stack.

    Args:
        settings: The settings the reset would run with.

    Raises:
        ReportedError: Neither the environment nor the checkout's ``env/.env.api`` names
            the environment. It carries the guard's ``not_dev`` refusal.
    """
    if "env" in settings.model_fields_set:
        return
    refusal = error_body(CanaryResetRefusedError(CanaryRefusal.NOT_DEV))
    raise ReportedError(
        replace(
            refusal,
            message=(
                f"{refusal.message}: {_ENVIRONMENT_VARIABLE} is not set, and the reset does "
                f"not take the dev default; export {_ENVIRONMENT_VARIABLE}=dev, or add that "
                "line to env/.env.api as env-example/.env.api.example has it, then reset again"
            ),
        )
    )


def _report_unclosed_stores(unclosed: Sequence[str], destination: Path) -> None:
    """Report access stores that failed to close after the reset, once its keys are written.

    Args:
        unclosed: Type name of each error that closing a store raised.
        destination: The keys file the reset's keys were written to.

    Raises:
        ReportedError: A store failed to close. The message says the keys in the file are
            live, so the reset need not run again.
    """
    if not unclosed:
        return
    raise ReportedError(
        ErrorBody(
            500,
            "internal_error",
            f"the reset succeeded, and its keys in {destination} are live, but closing the "
            f"access stores afterwards failed ({', '.join(unclosed)}); the keys file is "
            "complete, so the reset need not run again",
        )
    )


def _write_new_keys(destination: Path, payload: Mapping[str, object]) -> None:
    """Report whether a write failure occurred before or after the new keys became visible."""
    try:
        write_keys_file(destination, payload)
    except KeysDurabilityError as error:
        raise ReportedError(
            ErrorBody(
                500,
                "internal_error",
                f"the new keys in {destination} are live, but the directory sync failed. "
                "File durability after a crash is uncertain. Verify the file before using it.",
            )
        ) from error
    except OSError as error:
        raise ReportedError(
            ErrorBody(
                500,
                "internal_error",
                f"the reset succeeded, but its keys could not be written to {destination} "
                f"({type(error).__name__}); they cannot be shown again, so run `{_RERUN}` again",
            )
        ) from error


def _keys_payload(
    result: CanaryResetResult, environment: str, started: datetime
) -> dict[str, object]:
    """Return what the keys file holds, its raw keys still as ``SecretStr``.

    ``issued_at`` is when the reset started, so no key in the file is older. ``expires_at``
    is the longest key lifetime after that, the earliest any key in the file expires.
    """
    return {
        "version": KEYS_FILE_VERSION,
        "environment": environment,
        "issued_at": started.isoformat(timespec="seconds"),
        "expires_at": (started + MAX_LIFETIME[environment]).isoformat(timespec="seconds"),
        "tenants": sorted(result.admin_keys),
        "keys": dict(result.keys),
        "admin_keys": dict(result.admin_keys),
        "project_ids": dict(result.project_ids),
        "source_ids": dict(result.source_ids),
        "snapshot": result.snapshot.digest(),
    }


def _summary(result: CanaryResetResult, destination: Path) -> dict[str, object]:
    """Return what the command prints: tenants, counts, keys file and digest."""
    return {
        "tenants": sorted(result.admin_keys),
        "counts": {
            "keys": len(result.keys),
            "admin_keys": len(result.admin_keys),
            "project_ids": len(result.project_ids),
            "source_ids": len(result.source_ids),
        },
        "keys_file": str(destination),
        "snapshot": result.snapshot.digest(),
    }


def _revealed(value: object) -> object:
    """Return a value ``json`` can write: a ``SecretStr``'s secret, or a plain dict."""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(f"{type(value).__name__} cannot be written to the keys file")


def _worker_root() -> PurePosixPath:
    """Return the folder the stack's workers read local sources from, as they see it."""
    value = os.environ.get(LOCAL_SOURCE_ROOT, "").strip()
    if not value:
        raise typer.BadParameter(
            "not set; it is the folder the stack's workers read local sources from, such as "
            "/data/sources; add it to env/.env.database, as env-example/.env.database.example "
            "has it",
            param_hint=LOCAL_SOURCE_ROOT,
        )
    root = PurePosixPath(value)
    if not root.is_absolute():
        raise typer.BadParameter("must be an absolute path", param_hint=LOCAL_SOURCE_ROOT)
    return root


def _host_root(root: Path) -> Path:
    """Return the folder the stack mounts into its workers, read as dev.sh reads it."""
    try:
        folder = checkout_local_source_dir(root, os.environ)
    except ValueError as error:
        raise typer.BadParameter(str(error), param_hint=LOCAL_SOURCE_PATH) from None
    if folder is None:
        raise typer.BadParameter(
            "not set in env/.env.connector; set it to the folder scripts/deployment/dev.sh mounts",
            param_hint=LOCAL_SOURCE_PATH,
        )
    if not folder.is_dir():
        raise typer.BadParameter(
            f"{folder} is not a folder; set {LOCAL_SOURCE_PATH} in env/.env.connector to the "
            "folder scripts/deployment/dev.sh mounts",
            param_hint=LOCAL_SOURCE_PATH,
        )
    return folder
