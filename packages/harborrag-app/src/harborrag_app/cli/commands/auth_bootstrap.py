"""Create a tenant's first admin, or a new key for an existing one, from an operator command.

Under access control an admin can only come from here: every other access change needs an
existing admin's key. The key's secret is written once, before the commit, to a file the
operator names, created with ``O_EXCL`` and mode 0600, and never printed. Every option is
checked, and the management DSN file is read, before that file's directory is prepared and
before any migration. When the commit's outcome is unknown the file is kept and the
operator is told how to check the key.
"""

from __future__ import annotations

import logging
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from harborrag_app.cli.commands.auth_keys import (
    _guarded,
    check_secret_output,
    default_secret_output,
    operator_identity,
    parse_duration,
    runtime_settings,
    write_secret_file,
)
from harborrag_app.cli.globals import (
    GLOBAL_OPTIONS_PANEL,
    TENANT_ENV,
    ConfigOption,
    OutputOption,
    ProfileOption,
    YesOption,
    current_globals,
)
from harborrag_app.cli.invoke import ReportedError, release_held_logs, run_standalone
from harborrag_app.cli.project import invocation_path
from harborrag_app.cli.typer_app import new_typer
from harborrag_app.operations.errors import ErrorBody
from harborrag_core.contracts.errors import (
    AccessChangeNotAppliedError,
    HarborAlreadyExistsError,
    HarborValidationError,
)
from harborrag_core.schemas.ids import TenantId
from harborrag_engine.security import DEFAULT_ADMIN_GROUP, BootstrapRequest
from harborrag_engine.security.access_admin_inputs import check_bootstrap, check_reissue

if TYPE_CHECKING:
    from harborrag_core.security.access_admin import IssuedKey
    from harborrag_runtime.config.settings import RuntimeSettings

logger = logging.getLogger("harborrag.app.cli.auth_bootstrap")

_DEFINITIVE_REFUSALS = (HarborAlreadyExistsError, HarborValidationError)

Deliver = Callable[["IssuedKey"], Awaitable[None]]
"""Puts a new key's secret where its holder can read it, before the key is committed."""

app = new_typer(help="Create the first admin of a tenant.")


async def _deliver_then_commit[T](
    issue: Callable[[Deliver], Awaitable[T]], destination: Path, tenant_id: TenantId
) -> T:
    """Run ``issue``, which writes the key to ``destination`` before it commits.

    The file is removed only when the store definitively refused the change, or failed,
    before it committed. After any other failure the commit's outcome is unknown, so the file stays,
    the key ID and path are reported, and an interrupt or cancellation is re-raised. A file
    this run did not create is never removed.

    Args:
        issue: The bootstrap or reissue, called with the delivery to make.
        destination: New file to receive the key.
        tenant_id: Tenant of the key, named in the advice on an unknown outcome.

    Returns:
        What ``issue`` returns.

    Raises:
        ReportedError: The secret file could not be written or the store failed, and
            nothing was committed; or the commit's outcome is unknown.
    """
    delivered_key_id: str | None = None

    async def deliver(issued: IssuedKey) -> None:
        nonlocal delivered_key_id
        try:
            write_secret_file(destination, issued.raw_key)
        except OSError as error:
            raise ReportedError(
                ErrorBody(
                    500,
                    "internal_error",
                    "could not write the secret file; nothing was created, "
                    "fix the path and run the command again",
                )
            ) from error
        delivered_key_id = str(issued.key_id)

    try:
        return await _guarded(issue(deliver))
    except _DEFINITIVE_REFUSALS:
        if delivered_key_id is not None:
            _remove_undelivered_file(destination)
        raise
    except AccessChangeNotAppliedError as error:
        _remove_undelivered_file(destination)
        raise ReportedError(
            ErrorBody(
                503,
                "dependency_unavailable",
                "the control database failed before the key was saved; nothing was created, "
                "so check the management login and the database, then run the command again",
            )
        ) from error
    except BaseException as failure:
        if delivered_key_id is None:
            raise
        message = _unknown_outcome_message(delivered_key_id, destination, tenant_id)
        if not isinstance(failure, Exception):
            logger.error(message)
            release_held_logs()
            raise
        raise ReportedError(
            ErrorBody(
                500,
                "internal_error",
                message,
                {"key_id": delivered_key_id, "secret_written_to": str(destination)},
            )
        ) from failure


def _unknown_outcome_message(key_id: str, destination: Path, tenant_id: TenantId) -> str:
    """Tell the operator how to learn whether a key whose commit outcome is unknown is valid."""
    list_command = shlex.join(["harborrag", "auth", "keys", "list", "--tenant", str(tenant_id)])
    return (
        f"the outcome of the bootstrap is unknown; key {key_id} may be valid and its secret "
        f"is in {destination}. Run `{list_command}` and look for the key: if it is listed, "
        "keep the file. If not, the commit may still be finishing, so keep the file too and "
        "run the same command again with a new --secret-output; delete this file only if "
        "that run succeeds"
    )


def _remove_undelivered_file(destination: Path) -> None:
    """Remove the secret file of a key the store refused; a failure only logs."""
    try:
        destination.unlink(missing_ok=True)
    except OSError as error:
        logger.warning(
            "could not remove the undelivered secret file %s: %s",
            destination,
            type(error).__name__,
        )
        release_held_logs()


def _check_admin_options(*, reissue: bool, name: str | None, group_name: str | None) -> None:
    """Refuse ``--name`` missing for a first admin, or ``--name`` or ``--group-name`` on a reissue."""
    if reissue and (name is not None or group_name is not None):
        raise typer.BadParameter(
            "--name and --group-name set up a new admin; --reissue keeps the existing user "
            "and groups, so pass neither"
        )
    if not reissue and name is None:
        raise typer.BadParameter("pass --name, the admin's display name")


async def _bootstrap(
    settings: RuntimeSettings, request: BootstrapRequest, destination: Path
) -> object:
    """Create the first admin and return the IDs, expiry and file to print."""
    from harborrag_runtime.security import access_operations  # noqa: PLC0415

    created = await _deliver_then_commit(
        lambda deliver: access_operations.bootstrap_admin(settings, request, deliver=deliver),
        destination,
        request.tenant_id,
    )
    return {
        "tenant_id": str(request.tenant_id),
        "user_id": str(created.user_id),
        "group_id": str(created.group_id),
        "grant_id": str(created.grant_id),
        "key_id": str(created.key.key_id),
        "environment": settings.env,
        "expires_at": created.key.expires_at.isoformat(),
        "secret_written_to": str(destination),
    }


async def _reissue(
    settings: RuntimeSettings, request: BootstrapRequest, destination: Path
) -> object:
    """Issue the existing admin a new key and return its owner, ID, expiry and file to print."""
    from harborrag_runtime.security import access_operations  # noqa: PLC0415

    key = await _deliver_then_commit(
        lambda deliver: access_operations.reissue_admin_key(settings, request, deliver=deliver),
        destination,
        request.tenant_id,
    )
    return {
        "tenant_id": str(request.tenant_id),
        "user_id": str(key.owner.id),
        "key_id": str(key.key_id),
        "environment": settings.env,
        "expires_at": key.expires_at.isoformat(),
        "secret_written_to": str(destination),
    }


@app.command("bootstrap-admin")
def bootstrap_admin(  # noqa: PLR0913 - one parameter per documented option, plus the global options
    *,
    email: Annotated[str, typer.Option("--email", help="The admin's email.")],
    expires_in: Annotated[
        str, typer.Option("--expires-in", help="Key lifetime such as 7d or 12h; required.")
    ],
    name: Annotated[
        str | None,
        typer.Option("--name", help="The admin's display name; required unless --reissue."),
    ] = None,
    key_name: Annotated[str, typer.Option("--key-name", help="Name of the admin's key.")] = "admin",
    group_name: Annotated[
        str | None,
        typer.Option(
            "--group-name",
            help=f"Name of the admin group; default {DEFAULT_ADMIN_GROUP}. Not with --reissue.",
        ),
    ] = None,
    reissue: Annotated[
        bool,
        typer.Option(
            "--reissue",
            help=(
                "Issue a new key to the existing admin named by --email, whose key expired, was "
                "revoked or was lost. Revokes no key and creates no user, group or grant."
            ),
        ),
    ] = False,
    secret_output: Annotated[
        Path | None,
        typer.Option(
            "--secret-output",
            callback=invocation_path(),
            help="New file to receive the key (mode 0600); default ~/.harborrag/keys/<key-name>.key.",
        ),
    ] = None,
    migrate: Annotated[
        bool,
        typer.Option(
            "--migrate",
            help="Apply pending control-plane migrations if the control database is behind.",
        ),
    ] = False,
    tenant: Annotated[
        str | None,
        typer.Option(
            "--tenant",
            metavar="TENANT_ID",
            help=(
                "Tenant to bootstrap; required. Never defaults: "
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
    """Create a tenant's first admin, or with --reissue a new key for an existing admin.

    Without --reissue, creates the admin user, an admin group with an admin grant on the
    whole tenant, and a personal key. With --reissue, gives a new personal key to the user
    named by --email, who must be in a group with an admin grant on the whole tenant. The
    key's secret goes only to the output file. Prints the IDs, the key's environment and
    expiry, and the file. The key works only on a server with the same HARBORRAG_ENV.
    """
    if tenant is None:
        raise typer.BadParameter(
            "pass an explicit --tenant; bootstrapping never uses the default tenant "
            "or HARBORRAG_TENANT_ID"
        )
    _check_admin_options(reissue=reissue, name=name, group_name=group_name)
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    tenant_id = TenantId(tenant)
    destination = secret_output if secret_output is not None else default_secret_output(key_name)
    lifetime = parse_duration(expires_in)

    async def call() -> object:
        from harborrag_runtime.security import api_key_operations  # noqa: PLC0415

        settings = runtime_settings()  # refuse to start before touching the filesystem
        request = BootstrapRequest(
            tenant_id=tenant_id,
            email=email,
            display_name=name or "",
            operator=operator_identity(),
            key_name=key_name,
            lifetime=lifetime,
            group_name=DEFAULT_ADMIN_GROUP if group_name is None else group_name,
        )
        (check_reissue if reissue else check_bootstrap)(request, settings.env)
        check_secret_output(destination)
        if "env" not in settings.model_fields_set:
            logger.warning(
                "HARBORRAG_ENV is not set, so the key is for the dev environment; "
                "a staging or prod server refuses it"
            )
        if await _guarded(api_key_operations.ensure_key_schema(settings, migrate=migrate)):
            logger.warning("applied the pending control-plane migrations")
        if reissue:
            return await _reissue(settings, request, destination)
        return await _bootstrap(settings, request, destination)

    run_standalone(call, globals=resolved)
