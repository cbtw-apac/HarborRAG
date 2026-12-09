"""Issue, list and revoke MCP reader keys.

The secret is written once to a file the operator names, created with
``O_EXCL`` and mode 0600, and never printed: terminal scrollback, shell
recordings and CI logs all outlive a key's usefulness. The control database DSN is
read from the file ``HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE`` names, so it never appears
in argv or shell history. Operator notices go through the CLI log, which the kernel
holds until the command succeeds, so a failure's stderr is its error report alone.
"""

from __future__ import annotations

import getpass
import logging
import os
import re
import socket
import stat
from collections.abc import Awaitable
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from harborrag_app.cli.globals import (
    GLOBAL_OPTIONS_PANEL,
    TENANT_ENV,
    ConfigOption,
    OutputOption,
    ProfileOption,
    TenantOption,
    YesOption,
    current_globals,
)
from harborrag_app.cli.invoke import (
    LocalSetupError,
    ReportedError,
    release_held_logs,
    run_standalone,
)
from harborrag_app.cli.project import invocation_path
from harborrag_app.cli.typer_app import new_typer
from harborrag_app.operations.errors import ErrorBody
from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_core.invariants import HarborInvariantError

if TYPE_CHECKING:
    from pydantic import ValidationError

logger = logging.getLogger("harborrag.app.cli.auth_keys")

app = new_typer(no_args_is_help=True, help="Hashed, tenant-bound MCP reader keys with a TTL.")

_DURATION_RE = re.compile(r"^(\d{1,6})([dhm])$")  # bounded: no OverflowError from timedelta
_UNITS = {"d": timedelta(days=1), "h": timedelta(hours=1), "m": timedelta(minutes=1)}


def parse_duration(value: str) -> timedelta:
    """``90d``, ``12h`` or ``30m``; the key policy applies its own limits."""

    match = _DURATION_RE.fullmatch(value.strip())
    if match is None:
        raise typer.BadParameter("use a number followed by d, h or m, for example 30d or 12h")
    return int(match.group(1)) * _UNITS[match.group(2)]


def operator_identity() -> str:
    """Who ran the command, for the audit trail; access control is the DB credential.

    A user with no name, such as a container running as an arbitrary UID with no
    passwd entry, is recorded by its numeric ID instead of failing the command.
    """

    try:
        user = getpass.getuser()
    except (ImportError, KeyError, OSError):
        user = f"uid-{os.getuid()}" if hasattr(os, "getuid") else "unknown"
    return f"{user}@{socket.gethostname()}"


DEFAULT_KEY_DIR = Path("~/.harborrag/keys")


def default_secret_output(name: str) -> Path:
    """``~/.harborrag/keys/<name>.key``: private to the operator, created on demand."""

    return (DEFAULT_KEY_DIR / f"{name}.key").expanduser()


def check_secret_output(path: Path) -> None:
    """Prepare a safe destination before a key exists to deliver.

    A missing parent directory is created owner-only rather than refused, and so
    is each missing directory above it: the common first run is a fresh operator
    machine, and the MCP server refuses to start when ``~/.harborrag``, its default
    audit directory, is open to other users. An existing directory keeps its mode.
    One that other users can write to is still refused, and so is an existing file.
    """

    if path.exists():
        raise typer.BadParameter(f"{path} already exists; choose a new file for the secret")
    parent = path.resolve().parent
    if not parent.exists():
        try:
            _make_private_directories(parent)
        except OSError as error:
            raise typer.BadParameter(f"cannot create {parent}: {type(error).__name__}") from None
    elif not parent.is_dir():
        raise typer.BadParameter(f"{parent} is not a directory")
    # Windows reports a synthetic st_mode (directories look 0o777), so the POSIX
    # world-writable test is meaningless there; access is governed by NTFS ACLs.
    if os.name != "nt" and parent.stat().st_mode & stat.S_IWOTH:
        raise typer.BadParameter(f"{parent} is world-writable; use a private directory")


def _make_private_directories(directory: Path) -> None:
    """Create ``directory`` and each missing directory above it with mode 0700."""
    missing = [path for path in (directory, *directory.parents) if not path.exists()]
    for path in reversed(missing):
        path.mkdir(mode=0o700, exist_ok=True)


def write_secret_file(path: Path, secret: str) -> None:
    # O_EXCL: fail if the file appeared meanwhile. 0600: owner-only from the start.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(secret + "\n")


MANAGEMENT_DSN_FILE_ENV = "HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE"


def read_management_dsn() -> str:
    """Read the management DSN from the file ``MANAGEMENT_DSN_FILE_ENV`` names.

    The DSN lives in a file so it never appears in argv or shell history. No message
    names the file's path or its contents.

    Returns:
        The DSN, stripped of surrounding whitespace.

    The file is opened once, and its type and mode are checked on that open
    descriptor, so a file swapped in after the check is never read. ``O_NONBLOCK``
    keeps a FIFO from blocking the open; it is then refused as not a regular file.

    Raises:
        LocalSetupError: The variable is unset, or the file is not a regular file, is
            readable by other users, is unreadable, is not UTF-8 or is empty; reported
            as the operator's configuration error.
    """

    location = os.environ.get(MANAGEMENT_DSN_FILE_ENV, "").strip()
    if not location:
        raise LocalSetupError(
            HarborConfigurationError(
                f"set {MANAGEMENT_DSN_FILE_ENV} to a file holding the management DSN"
            )
        )
    path = Path(location).expanduser()
    flags = os.O_RDONLY
    for optional in ("O_CLOEXEC", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, optional, 0)
    try:
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as handle:
            metadata = os.fstat(handle.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                raise LocalSetupError(
                    HarborConfigurationError(
                        f"the file {MANAGEMENT_DSN_FILE_ENV} names is not a regular file"
                    )
                )
            if os.name != "nt" and metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise LocalSetupError(
                    HarborConfigurationError(
                        f"the file {MANAGEMENT_DSN_FILE_ENV} names is readable by other users; "
                        "restrict it to mode 0600"
                    )
                )
            raw = handle.read()
    except OSError as error:
        raise LocalSetupError(
            HarborConfigurationError(
                f"cannot read the file {MANAGEMENT_DSN_FILE_ENV} names: {type(error).__name__}"
            )
        ) from None
    try:
        dsn = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise LocalSetupError(
            HarborConfigurationError(f"the file {MANAGEMENT_DSN_FILE_ENV} names is not UTF-8 text")
        ) from None
    if not dsn:
        raise LocalSetupError(
            HarborConfigurationError(f"the file {MANAGEMENT_DSN_FILE_ENV} names is empty")
        )
    return dsn


async def _guarded[T](operation: Awaitable[T]) -> T:
    """Await a key-store call, raising the failures an operator can fix as ``ReportedError``.

    Every message here is authored in this repository and names no input or secret; any other
    exception reaches the error boundary, which reports it without its text.
    """
    from harborrag_core.ports.api_keys import AuthStoreUnavailable
    from harborrag_engine.security import ApiKeyPolicyError, TenantNotFound
    from harborrag_runtime.security.api_key_operations import (
        ApiKeyRejected,
        ApiKeySchemaBehind,
        ApiKeySchemaMissing,
        ApiKeySchemaUnstamped,
    )

    try:
        return await operation
    except TenantNotFound as error:
        raise ReportedError(ErrorBody(422, "reference_not_found", str(error))) from error
    except ApiKeyPolicyError as error:
        raise ReportedError(ErrorBody(422, "validation_error", str(error))) from error
    except (ApiKeySchemaMissing, ApiKeySchemaBehind, ApiKeySchemaUnstamped) as error:
        raise ReportedError(ErrorBody(503, "not_ready", str(error))) from error
    except ApiKeyRejected as error:
        raise ReportedError(ErrorBody(409, "invalid_state", str(error))) from error
    except AuthStoreUnavailable as error:
        raise ReportedError(ErrorBody(503, "dependency_unavailable", str(error))) from error
    except Exception as error:
        from sqlalchemy.exc import IntegrityError

        if isinstance(error, IntegrityError):
            rejected = ErrorBody(409, "invalid_state", str(ApiKeyRejected()))
            raise ReportedError(rejected) from None
        raise


def settings_overrides(root: Path | None) -> dict[str, Any]:
    """Settings a checkout supplies when the environment does not.

    ``HARBORRAG_ENV`` comes from ``env/.env.api`` so an issued key carries the
    environment the server runs with; an exported variable wins. The control
    database never comes from the checkout: ``read_management_dsn`` supplies it.
    """

    from harborrag_runtime.config.checkout import checkout_environment_name

    overrides: dict[str, Any] = {}
    if root is None:
        return overrides
    if "HARBORRAG_ENV" not in os.environ:
        name = checkout_environment_name(root)
        if name:
            overrides["env"] = name
    return overrides


_CONTROL_DB_VARIABLE = "HARBORRAG_CONTROL_DB_URL"


def _settings() -> Any:
    """Runtime settings for the control database, whose DSN is the management DSN file's.

    A DSN that names SQLite is warned about at once: no MCP server reads a local
    SQLite file, so a failure on that database needs the hint.

    Raises:
        LocalSetupError: The DSN file or the settings are invalid; reported as the
            operator's configuration error. A rule the DSN breaks names the DSN file,
            since ``HARBORRAG_CONTROL_DB_URL`` has no effect here.
    """

    from pydantic import ValidationError

    from harborrag_app.cli.project import find_legacy_checkout
    from harborrag_runtime.config.settings import RuntimeSettings

    dsn = read_management_dsn()
    try:
        overrides = settings_overrides(find_legacy_checkout())
        overrides["control_db_url"] = dsn  # wins over HARBORRAG_CONTROL_DB_URL
        settings = RuntimeSettings(**overrides)
    except ValidationError as error:
        raise LocalSetupError(_dsn_file_error(error) or error) from error
    except Exception as error:
        raise LocalSetupError(error) from error
    if dsn.lower().startswith("sqlite"):
        logger.warning(
            "the management DSN names a local SQLite database, which no MCP server reads; "
            "point %s at a file holding the control database DSN the MCP server uses",
            MANAGEMENT_DSN_FILE_ENV,
        )
        release_held_logs()
    return settings


def _dsn_file_error(error: ValidationError) -> HarborConfigurationError | None:
    """Reword a settings rule the management DSN breaks so it names the DSN file.

    Args:
        error: The ``ValidationError`` the runtime settings raised.

    Returns:
        The rule, worded for the DSN file, or ``None`` when the DSN broke no rule.
    """
    for detail in error.errors(include_url=False, include_input=False):
        message = str(detail["msg"]).removeprefix("Value error, ")
        if "control_db_url" in detail["loc"] or _CONTROL_DB_VARIABLE in message:
            where = f"the DSN in the file {MANAGEMENT_DSN_FILE_ENV} names"
            return HarborConfigurationError(message.replace(_CONTROL_DB_VARIABLE, where))
    return None


@app.command("create")
def create(  # noqa: PLR0913 - one parameter per documented option, plus the global options
    owner: Annotated[str, typer.Option("--owner", help="user-<name> or svc-<name>.")],
    name: Annotated[str, typer.Option("--name", help="Device or workload, e.g. alex-laptop.")],
    expires_in: Annotated[
        str, typer.Option("--expires-in", help="Lifetime such as 30d or 12h; required.")
    ],
    secret_output: Annotated[
        Path | None,
        typer.Option(
            "--secret-output",
            callback=invocation_path(),
            help="New file to receive the key (mode 0600); default ~/.harborrag/keys/<name>.key.",
        ),
    ] = None,
    migrate: Annotated[
        bool,
        typer.Option(
            "--migrate",
            help="Apply pending control-plane migrations if the key table is missing.",
        ),
    ] = False,
    tenant: Annotated[
        str | None,
        typer.Option(
            "--tenant",
            metavar="TENANT_ID",
            help=(
                "Tenant that owns the key; required. Never defaults: "
                f"{TENANT_ENV} and the profile are ignored."
            ),
            rich_help_panel=GLOBAL_OPTIONS_PANEL,
        ),
    ] = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Create a reader key for an explicit tenant; the secret goes only to the output file.

    Prints the key's id, tenant, owner, name, expiry and the file holding the secret.
    """

    if tenant is None:
        raise typer.BadParameter(
            "pass an explicit --tenant; creating never uses the default tenant "
            "or HARBORRAG_TENANT_ID"
        )
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    lifetime = parse_duration(expires_in)
    operator = operator_identity()

    async def call() -> object:
        from harborrag_engine.security import ApiKeyPolicyError, check_key_name
        from harborrag_runtime.security import api_key_operations  # noqa: PLC0415

        settings = _settings()  # refuse to start before touching the filesystem
        try:
            check_key_name(name)  # before the name becomes a path whose directories get created
        except ApiKeyPolicyError as error:
            raise ReportedError(ErrorBody(422, "validation_error", str(error))) from error
        destination = secret_output or default_secret_output(name)
        check_secret_output(destination)
        if await _guarded(api_key_operations.ensure_key_schema(settings, migrate=migrate)):
            logger.warning("applied the pending control-plane migrations")
        created = await _guarded(
            api_key_operations.create_key(
                settings,
                operator=operator,
                tenant_id=resolved.tenant,
                owner=owner,
                name=name,
                lifetime=lifetime,
            )
        )
        try:
            write_secret_file(destination, created.raw_key)
        except OSError:
            await _guarded(
                api_key_operations.revoke_key(
                    settings,
                    operator=operator,
                    key_id=created.key_id,
                    reason="secret delivery failed",
                )
            )
            raise ReportedError(
                ErrorBody(
                    500,
                    "internal_error",
                    "could not write the secret file; the key was revoked, "
                    "fix the path and create a new one",
                    {"key_id": created.key_id},
                )
            ) from None
        return {
            "key_id": created.key_id,
            "tenant_id": created.tenant_id,
            "owner": created.owner,
            "name": created.name,
            "expires_at": created.expires_at.isoformat(),
            "secret_written_to": str(destination),
        }

    run_standalone(call, globals=resolved)


@app.command("list")
def list_keys(
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """List the tenant's keys with their state; never shows hashes or secrets."""

    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    operator = operator_identity()

    async def call() -> object:
        from harborrag_runtime.security import api_key_operations  # noqa: PLC0415

        settings = _settings()
        await _guarded(
            api_key_operations.ensure_key_schema(settings, migrate=False, require_head=False)
        )
        keys = await _guarded(
            api_key_operations.list_keys(settings, operator=operator, tenant_id=resolved.tenant)
        )
        return {"keys": keys}

    run_standalone(call, globals=resolved)


@app.command("revoke")
def revoke(  # noqa: PLR0913 - the selectors plus the global options
    reason: Annotated[str, typer.Option("--reason", help="Recorded in the audit trail.")],
    key_id: Annotated[
        str | None, typer.Option("--key-id", help="One key; do not combine with --tenant.")
    ] = None,
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Every active key of one owner; needs an explicit --tenant."),
    ] = None,
    tenant: Annotated[
        str | None,
        typer.Option(
            "--tenant",
            metavar="TENANT_ID",
            help=(
                "Required with --owner, and not allowed with --key-id. Never defaults: "
                f"{TENANT_ENV} and the profile are ignored."
            ),
            rich_help_panel=GLOBAL_OPTIONS_PANEL,
        ),
    ] = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Revoke one key by id, or all active keys of an owner in a tenant (offboarding).

    Pass --key-id alone, or --owner together with an explicit --tenant.
    """

    by_id = key_id is not None and tenant is None and owner is None
    by_owner = key_id is None and tenant is not None and owner is not None
    if not (by_id or by_owner):
        raise typer.BadParameter(
            "pass either --key-id alone, or --owner together with an explicit --tenant; "
            "revoking never uses the default tenant or HARBORRAG_TENANT_ID"
        )
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    operator = operator_identity()

    async def call() -> object:
        from harborrag_runtime.security import api_key_operations  # noqa: PLC0415

        settings = _settings()
        await _guarded(
            api_key_operations.ensure_key_schema(settings, migrate=False, require_head=False)
        )
        if key_id is not None:
            outcome = await _guarded(
                api_key_operations.revoke_key(
                    settings, operator=operator, key_id=key_id, reason=reason
                )
            )
            if outcome == "not_found":
                raise ReportedError(
                    ErrorBody(
                        404,
                        "not_found",
                        "no key has that id; list the tenant's keys to find it",
                    )
                )
            return {
                "revoked": [key_id] if outcome == "revoked" else [],
                "already_revoked": outcome == "already_revoked",
            }
        if owner is None:  # pragma: no cover - excluded by the selector check
            raise HarborInvariantError("revoke selectors must have been validated")
        revoked = await _guarded(
            api_key_operations.revoke_owner(
                settings,
                operator=operator,
                tenant_id=resolved.tenant,
                owner=owner,
                reason=reason,
            )
        )
        return {"revoked": revoked, "active_keys": len(revoked)}

    run_standalone(call, globals=resolved)
