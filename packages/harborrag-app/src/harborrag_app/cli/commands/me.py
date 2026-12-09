"""``harborrag me``: who the CLI acts as."""

from __future__ import annotations

from harborrag_app.cli.globals import (
    ConfigOption,
    OutputOption,
    ProfileOption,
    TenantOption,
    YesOption,
    current_globals,
)
from harborrag_app.cli.invoke import run_standalone
from harborrag_app.cli.local_mode import cli_scope


def command(
    *,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Show the local operator the CLI acts as and the tenant it acts in."""
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )

    async def _local_operator() -> object:
        scope = cli_scope(resolved.tenant)
        return {"principal": scope.principal.subject, "tenant_id": scope.tenant_id, "mode": "local"}

    run_standalone(_local_operator, globals=resolved)
