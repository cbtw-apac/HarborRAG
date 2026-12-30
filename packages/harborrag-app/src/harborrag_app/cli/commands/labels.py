"""Label existing evidence points and graph records with their document's source labels.

Both commands run against the local stores and print the report. A run that finds a gap
exits 4, except a dry run. A tenant with no ``tenants`` row exits 3, and one with no
evidence collection or graph exits 4. Progress lines and the resume hint go to stderr and
carry IDs and counts only.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import asdict
from typing import Annotated, NoReturn

import typer

from harborrag_app.cli.commands.auth_keys import runtime_settings
from harborrag_app.cli.globals import (
    ConfigOption,
    Globals,
    OutputOption,
    ProfileOption,
    TenantOption,
    YesOption,
    current_globals,
)
from harborrag_app.cli.invoke import ReportedError, run_standalone
from harborrag_app.cli.output import print_body
from harborrag_app.cli.typer_app import new_typer
from harborrag_app.operations.errors import ErrorBody
from harborrag_core.contracts.errors import StorageNotFoundError
from harborrag_engine.ingestion.maintenance import (
    BackfillMode,
    LabelBackfillReport,
    LabelBackfillRequest,
    PageProgress,
)

app = new_typer(
    no_args_is_help=True,
    help="Label existing points and graph records with their source (labels backfill|verify).",
)

_DEFAULT_BATCH_SIZE = 500
_MAX_BATCH_SIZE = 5_000
_GAPS_MESSAGE = "labels are incomplete; see details.gaps"
_NO_STORE = (
    "the tenant has no evidence collection or no graph: nothing was ingested for it yet, or "
    "the store lost it. The backfill labels stored points and graph records but never "
    "creates them; ingest the tenant's sources, again if their points or records were lost"
)

SourceOption = Annotated[
    list[str] | None,
    typer.Option(
        "--source",
        metavar="SOURCE_ID",
        help=(
            "Limit the run to this source (sources.id); repeat for several. A run with "
            "--source cannot verify the tenant: the tenant-wide counts of unlabelled points "
            "and graph records and the unmapped documents are not gaps. Run without --source "
            "to verify the tenant. A source with no documents is a gap."
        ),
    ),
]
BatchSizeOption = Annotated[
    int,
    typer.Option(
        "--batch-size",
        min=1,
        max=_MAX_BATCH_SIZE,
        help="Documents per page; a backfill also fills PostgreSQL labels in batches this size.",
    ),
]


class _Progress:
    """Print one stderr line per progress event and remember where to resume."""

    def __init__(self) -> None:
        self.last: PageProgress | None = None

    def __call__(self, page: PageProgress) -> None:
        """Print the event's line to stderr; keep a page with a cursor as the resume point.

        A source's scope event has no cursor, so the last finished page stays the point
        to resume from.
        """
        if page.after is not None:
            self.last = page
        print(
            f"pass={page.mode.value} source={page.source_id} after={page.after} "
            f"points={page.points_updated} graph={page.graph_updated}",
            file=sys.stderr,
        )

    def print_resume_hint(self) -> None:
        """Print how to resume after the last page, if one finished."""
        if self.last is None or self.last.mode is BackfillMode.VERIFY or self.last.after is None:
            return
        print(
            f"interrupted: resume with --source {self.last.source_id} "
            f"--after-document {self.last.after}",
            file=sys.stderr,
        )


def _body(report: LabelBackfillReport) -> dict[str, object]:
    """Return the report as a JSON-ready body with its gaps and verdict.

    A dry run has no verdict: it lists what is mislabelled in its counts, not as gaps, so a
    ``true`` would read as a tenant that is ready for traffic.
    """
    fields = {
        key: list(value) if isinstance(value, tuple) else value
        for key, value in asdict(report).items()
    }
    body: dict[str, object] = {**fields, "mode": report.mode.value}
    body["gaps"] = list(report.gaps)
    body["passed"] = None if report.mode is BackfillMode.DRY_RUN else report.passed
    if report.source_ids:
        body["note"] = (
            "limited to the named sources: the tenant-wide counts are not computed, so this "
            "run does not verify the tenant; run without --source to do so"
        )
    return body


def _run(request: LabelBackfillRequest, *, globals: Globals) -> NoReturn:
    """Run the backfill, print its report and exit 4 when a verified run has a gap."""
    from harborrag_runtime.ingestion.maintenance.label_backfill_operations import (  # noqa: PLC0415
        run_label_backfill,
    )

    progress = _Progress()

    async def call() -> object:
        try:
            report = await run_label_backfill(runtime_settings(), request, on_page=progress)
        except asyncio.CancelledError:
            progress.print_resume_hint()
            raise
        except StorageNotFoundError as error:
            raise ReportedError(ErrorBody(409, "invalid_state", _NO_STORE)) from error
        body = _body(report)
        if report.passed or request.mode is BackfillMode.DRY_RUN:
            return body
        print_body(None, body, output=globals.output)
        raise ReportedError(
            ErrorBody(409, "invalid_state", _GAPS_MESSAGE, {"gaps": list(report.gaps)})
        )

    run_standalone(call, globals=globals)


@app.command("backfill")
def backfill(  # noqa: PLR0913 - the command's options plus the global options
    *,
    source: SourceOption = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help=(
                "Count what would change and write nothing. Exits 0 even when it finds "
                "gaps, and 4 when the tenant has no evidence collection or graph."
            ),
        ),
    ] = False,
    batch_size: BatchSizeOption = _DEFAULT_BATCH_SIZE,
    after_document: Annotated[
        str | None,
        typer.Option(
            "--after-document",
            metavar="DOCUMENT_ID",
            help="Resume after this document; needs exactly one --source.",
        ),
    ] = None,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Fill missing labels in PostgreSQL, label points and graph records, then verify.

    Safe to rerun and to resume. Never embeds and never changes a point ID or a vector.
    Never creates the evidence collection. Exits 3 for an unknown tenant.
    """
    sources = tuple(source or ())
    if after_document is not None and len(sources) != 1:
        raise typer.BadParameter("--after-document needs exactly one --source")
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    request = LabelBackfillRequest(
        resolved.tenant,
        BackfillMode.DRY_RUN if dry_run else BackfillMode.APPLY,
        source_ids=sources,
        batch_size=batch_size,
        after_document=after_document,
    )
    _run(request, globals=resolved)


@app.command("verify")
def verify(  # noqa: PLR0913 - the command's options plus the global options
    *,
    source: SourceOption = None,
    batch_size: BatchSizeOption = _DEFAULT_BATCH_SIZE,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    """Check every point and graph record carries its source's labels; write no label.

    Adds the label indexes an existing evidence collection lacks, but never creates a
    collection. Exits 4 when a gap is found or the tenant has no evidence collection or
    graph, and 3 for an unknown tenant.
    """
    resolved = current_globals(
        tenant=tenant, output=output, profile=profile, config=config, yes=yes
    )
    request = LabelBackfillRequest(
        resolved.tenant,
        BackfillMode.VERIFY,
        source_ids=tuple(source or ()),
        batch_size=batch_size,
    )
    _run(request, globals=resolved)
