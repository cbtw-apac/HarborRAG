"""``harborrag schedules``: create, list, read and control ingestion schedules."""

from __future__ import annotations

import re
import sys
from typing import Annotated

import click
import typer

from harborrag_app.cli.bodies import load_body
from harborrag_app.cli.commands.connections import parse_ref
from harborrag_app.cli.globals import (
    ConfigOption,
    OutputOption,
    ProfileOption,
    TenantOption,
    YesOption,
    current_globals,
)
from harborrag_app.cli.invoke import Outcome, run_operation
from harborrag_app.cli.paging import (
    DEFAULT_LIMIT,
    AllOption,
    CursorOption,
    LimitOption,
    collect_pages,
)
from harborrag_app.cli.tenant_guard import confirm_deletion
from harborrag_app.cli.typer_app import new_typer
from harborrag_app.operations.etags import Preconditions
from harborrag_app.operations.local import LocalOperations
from harborrag_app.operations.schemas.connections import ID_PATTERN
from harborrag_app.operations.schemas.schedules import (
    ScheduleListQuery,
    SchedulePage,
    SchedulePauseRequest,
    ScheduleWriteRequest,
)
from harborrag_app.operations.scope import Scope
from harborrag_core.config_store.durations import parse_iso8601_duration_seconds

app = new_typer(help="Manage ingestion schedules.", no_args_is_help=True)

ScheduleArgument = Annotated[
    str, typer.Argument(metavar="SCHEDULE_ID", help="Schedule id, for example demo-hourly.")
]
FileOption = Annotated[
    str | None,
    typer.Option("--file", "-f", metavar="BODY", help="JSON or YAML body; - reads stdin."),
]
IntervalOption = Annotated[
    str | None,
    typer.Option("--interval", help="Time between runs, e.g. 30m, 1h, 1d or PT1H."),
]
IfMatchOption = Annotated[
    str | None, typer.Option("--if-match", help="Update only if the schedule still has this ETag.")
]


def parse_schedule_id(value: str) -> str:
    """Validate a schedule ID using the same constraints as the admin API."""
    if not re.fullmatch(ID_PATTERN, value):
        raise typer.BadParameter(
            "expected 1 to 63 lowercase letters, digits, '_' or '-', starting with a letter or digit",
            param_hint="SCHEDULE_ID",
        )
    return value


def _interval(value: str) -> str:
    """Translate a short duration to the ISO 8601 form accepted by the schedule service."""
    match = re.fullmatch(r"([0-9]+)([smhd])", value)
    if match:
        amount, unit = match.groups()
        value = f"P{amount}D" if unit == "d" else f"PT{amount}{unit.upper()}"
    try:
        parse_iso8601_duration_seconds(value)
    except ValueError:
        raise typer.BadParameter(
            "use a positive duration such as 30m, 1h, 1d or PT1H", param_hint="--interval"
        ) from None
    return value


@app.command("list")
def list_schedules(  # noqa: PLR0913 - the list filters plus the global options
    project_id: Annotated[
        str | None, typer.Option("--project-id", help="Only schedules for this project.")
    ] = None,
    connection_ref: Annotated[
        str | None,
        typer.Option("--connection-ref", help="Only this connection, e.g. demo/demo-tickets."),
    ] = None,
    operation: Annotated[
        str | None,
        typer.Option(
            "--operation", help="Only schedules for this operation, e.g. start_ingestion."
        ),
    ] = None,
    state: Annotated[
        str | None, typer.Option("--state", help="Only active or paused schedules.")
    ] = None,
    due_before: Annotated[
        str | None,
        typer.Option(
            "--due-before", metavar="DATE_TIME", help="Only schedules due before this time."
        ),
    ] = None,
    limit: LimitOption = DEFAULT_LIMIT,
    cursor: CursorOption = None,
    all_pages: AllOption = False,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """List schedules, newest first; use --all to follow every page."""
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    query = load_body(
        None,
        ScheduleListQuery,
        flags={
            "project_id": project_id,
            "connection_ref": connection_ref,
            "operation": operation,
            "state": state,
            "due_before": due_before,
            "limit": limit,
        },
    )

    async def call(operations: LocalOperations, scope: Scope) -> SchedulePage:
        async def fetch(after: str | None) -> SchedulePage:
            return await operations.list_schedules(
                scope, query.model_copy(update={"cursor": after})
            )

        return await collect_pages(fetch, cursor=cursor, follow=all_pages)

    run_operation("list_schedules", call, globals=resolved)


@app.command("get")
def get_schedule(  # noqa: PLR0913 - the schedule plus the global options
    schedule_id: ScheduleArgument,
    etag_only: Annotated[
        bool, typer.Option("--etag-only", help="Print only the raw ETag for use with --if-match.")
    ] = False,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Show one schedule and its recent slots."""
    schedule_id = parse_schedule_id(schedule_id)
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )

    async def call(operations: LocalOperations, scope: Scope) -> object:
        result = await operations.get_schedule(scope, schedule_id)
        if etag_only:
            typer.echo(result.etag)
            return Outcome(None, 0)
        return result

    run_operation("get_schedule", call, globals=resolved)


@app.command("create")
def create_schedule(  # noqa: PLR0913 - the body options plus the global options
    schedule_id: ScheduleArgument,
    file: FileOption = None,
    connection_ref: Annotated[
        str | None,
        typer.Option(
            "--connection-ref",
            metavar="REF",
            help="Connection to ingest: PROJECT_ID/CONNECTION_ID.",
        ),
    ] = None,
    interval: IntervalOption = None,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Create a schedule from flags or a body file; fails if its ID already exists."""
    schedule_id = parse_schedule_id(schedule_id)
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    if file is not None and (connection_ref is not None or interval is not None):
        raise click.UsageError("use --file or schedule flags, not both")
    fields: dict[str, object] = {}
    if connection_ref is not None:
        connection = parse_ref(connection_ref)
        fields["input"] = {
            "project_id": connection.project_id,
            "connection_id": connection.connection_id,
        }
    elif file is None:
        raise click.UsageError("provide --connection-ref PROJECT_ID/CONNECTION_ID, or --file")
    if interval is not None:
        fields["interval"] = _interval(interval)
    body = load_body(file, ScheduleWriteRequest, flags=fields)

    async def call(operations: LocalOperations, scope: Scope) -> object:
        return await operations.put_schedule(
            scope,
            schedule_id,
            body,
            preconditions=Preconditions(if_none_match="*"),
        )

    run_operation("put_schedule", call, globals=resolved, write=True)


@app.command("update")
def update_schedule(  # noqa: PLR0913 - the body options, ETag and global options
    schedule_id: ScheduleArgument,
    file: FileOption = None,
    interval: IntervalOption = None,
    if_match: IfMatchOption = None,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Change the interval, or replace the configuration from a body file."""
    schedule_id = parse_schedule_id(schedule_id)
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    if (file is None) == (interval is None):
        raise click.UsageError("provide either --interval or --file")
    if if_match is not None and not if_match.strip():
        raise typer.BadParameter("ETag cannot be blank", param_hint="--if-match")
    body = load_body(file, ScheduleWriteRequest, flags={}) if file is not None else None
    new_interval = _interval(interval) if interval is not None else None

    async def call(operations: LocalOperations, scope: Scope) -> object:
        updated = body
        if updated is None:
            current = await operations.get_schedule(scope, schedule_id)
            fields = current.body.model_dump(include=set(ScheduleWriteRequest.model_fields))
            fields.update(interval=new_interval, cron=None)
            updated = load_body(None, ScheduleWriteRequest, flags=fields)
            etag = current.etag if if_match is None else if_match
        else:
            etag = (
                (await operations.get_schedule(scope, schedule_id)).etag
                if if_match is None
                else if_match
            )
        return await operations.put_schedule(
            scope,
            schedule_id,
            updated,
            preconditions=Preconditions(if_match=etag),
        )

    run_operation("put_schedule", call, globals=resolved, write=True)


@app.command("pause")
def pause_schedule(  # noqa: PLR0913 - the reason plus the global options
    schedule_id: ScheduleArgument,
    reason: Annotated[
        str | None, typer.Option("--reason", help="Reason shown while the schedule is paused.")
    ] = None,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Pause an active schedule."""
    schedule_id = parse_schedule_id(schedule_id)
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    body = (
        None if reason is None else load_body(None, SchedulePauseRequest, flags={"reason": reason})
    )

    async def call(operations: LocalOperations, scope: Scope) -> object:
        return await operations.pause_schedule(scope, schedule_id, body)

    run_operation("pause_schedule", call, globals=resolved, write=True)


@app.command("resume")
def resume_schedule(  # noqa: PLR0913 - the schedule plus the global options
    schedule_id: ScheduleArgument,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Resume a paused schedule."""
    schedule_id = parse_schedule_id(schedule_id)
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )

    async def call(operations: LocalOperations, scope: Scope) -> object:
        return await operations.resume_schedule(scope, schedule_id)

    run_operation("resume_schedule", call, globals=resolved, write=True)


@app.command("trigger")
def trigger_schedule(  # noqa: PLR0913 - the schedule plus the global options
    schedule_id: ScheduleArgument,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Start one ingestion now with the schedule's input."""
    schedule_id = parse_schedule_id(schedule_id)
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )

    async def call(operations: LocalOperations, scope: Scope) -> object:
        return await operations.trigger_schedule(scope, schedule_id)

    run_operation("trigger_schedule", call, globals=resolved, write=True)


@app.command("delete")
def delete_schedule(  # noqa: PLR0913 - the schedule plus the global options
    schedule_id: ScheduleArgument,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Delete a schedule; any ingestion it started keeps running."""
    schedule_id = parse_schedule_id(schedule_id)
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    confirm_deletion(
        f"Delete schedule {schedule_id}?",
        yes=resolved.yes,
        interactive=sys.stdin.isatty(),
    )

    async def call(operations: LocalOperations, scope: Scope) -> None:
        await operations.delete_schedule(scope, schedule_id)

    run_operation("delete_schedule", call, globals=resolved, write=True)
