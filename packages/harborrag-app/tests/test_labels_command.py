"""``harborrag labels`` prints the backfill report and fails a verified run that has gaps."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import replace

import pytest
import yaml
from typer.testing import CliRunner

from harborrag_adapters.repositories.errors import (
    StorageErrorContext,
    StorageFailure,
    storage_failure_error,
)
from harborrag_adapters.repositories.graph.falkordb.knowledge_labels import (
    GraphTimeLimitRefusedError,
)
from harborrag_app.cli.commands import labels
from harborrag_app.cli.main import app
from harborrag_core.contracts.errors import HarborNotFoundError, StorageNotFoundError
from harborrag_core.storage import StorageFamily
from harborrag_engine.ingestion.maintenance import (
    BackfillMode,
    LabelBackfillReport,
    LabelBackfillRequest,
    PageProgress,
    SourceBackfillRow,
)
from harborrag_runtime.ingestion.maintenance import label_backfill_operations as operations

pytestmark = [pytest.mark.unit, pytest.mark.acl]

UNAVAILABLE_EXIT = 6
"""The exit code the runbook promises for a graph that ran out of time or refused its limit."""

_ROW = SourceBackfillRow(
    source_id="src_a",
    project_id="prj_a",
    documents=3,
    pages=1,
    points_mislabelled=2,
    points_updated=0,
    graph_mislabelled=0,
    graph_updated=0,
    points_expected=None,
    points_labelled=None,
    last_document_id="doc_3",
)


def _report(
    mode: BackfillMode = BackfillMode.VERIFY,
    *,
    gaps: bool = False,
    source_ids: tuple[str, ...] = (),
) -> LabelBackfillReport:
    row = replace(_ROW, points_expected=3, points_labelled=1)
    return LabelBackfillReport(
        tenant_id="tenant-a",
        mode=mode,
        sources=(row if gaps else _ROW,),
        unmapped=(),
        documents_filled=0,
        unlabelled_points=None,
        unlabelled_graph_records=None,
        source_ids=source_ids,
    )


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[LabelBackfillRequest]:
    """Stub settings and record the requests the stubbed backfill receives."""
    seen: list[LabelBackfillRequest] = []
    monkeypatch.setattr(labels, "runtime_settings", lambda: object())
    monkeypatch.setattr("harborrag_app.cli.project.find_legacy_checkout", lambda *a, **k: None)
    return seen


def _stub(
    monkeypatch: pytest.MonkeyPatch,
    seen: list[LabelBackfillRequest],
    report: LabelBackfillReport | None = None,
    error: Exception | None = None,
    pages: Sequence[PageProgress] = (),
) -> None:
    """Replace the backfill: record the request, report ``pages``, then raise or answer."""

    async def fake(
        _settings: object,
        request: LabelBackfillRequest,
        *,
        on_page: Callable[[PageProgress], None] | None = None,
    ) -> LabelBackfillReport:
        seen.append(request)
        for page in pages:
            assert on_page is not None
            on_page(page)
        if error is not None:
            raise error
        return report or _report(request.mode)

    monkeypatch.setattr(operations, "run_label_backfill", fake)


def _graph_context(operation: str) -> StorageErrorContext:
    """Return the storage context of one graph label read."""
    return StorageErrorContext(
        family=StorageFamily.GRAPH,
        backend="falkordb",
        instance_name="knowledge_graph",
        operation=operation,
    )


@pytest.mark.parametrize(("gaps", "code"), [(False, 0), (True, 4)], ids=["passed", "gaps"])
def test_verify_prints_its_report_as_yaml(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest], gaps: bool, code: int
) -> None:
    """Mutant killed: the mode left as an enum, which YAML refuses, so a pass exits 1."""
    _stub(monkeypatch, requests, _report(BackfillMode.VERIFY, gaps=gaps))

    result = CliRunner().invoke(app, ["labels", "verify", "--tenant", "tenant-a", "-o", "yaml"])

    assert result.exit_code == code, result.output
    assert yaml.safe_load(result.stdout)["mode"] == "verify"


def test_a_dry_run_gives_no_verdict(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """Mutant killed: ``passed: true`` for a dry run, which counts mislabelled points as no gap.

    The upgrade guide opens traffic on ``passed``, while search would return nothing.
    """
    _stub(monkeypatch, requests, _report(BackfillMode.DRY_RUN))

    result = CliRunner().invoke(
        app, ["labels", "backfill", "--tenant", "tenant-a", "--dry-run", "-o", "json"]
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["passed"] is None


def test_the_report_is_readable_in_a_terminal(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """Mutant killed: tuples left in the body, which the table view prints as raw Python."""
    _stub(monkeypatch, requests, _report(BackfillMode.VERIFY))

    result = CliRunner().invoke(app, ["labels", "verify", "--tenant", "tenant-a", "-o", "table"])

    assert result.exit_code == 0, result.output
    assert "({" not in result.stdout
    assert "()" not in result.stdout
    assert "('" not in result.stdout


def test_backfill_dry_run_prints_counts_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """A dry run prints the report and exits 0 even when it lists gaps.

    Mutant killed: a dry run with gaps exiting 4 like a verify, so an operator cannot
    count the work ahead without a failed command.
    """
    _stub(monkeypatch, requests, _report(BackfillMode.DRY_RUN, gaps=True))

    result = CliRunner().invoke(
        app, ["labels", "backfill", "--tenant", "tenant-a", "--dry-run", "-o", "json"]
    )

    assert result.exit_code == 0
    assert json.loads(result.stdout)["sources"][0]["points_mislabelled"] == 2
    assert requests[0].mode is BackfillMode.DRY_RUN


def test_verify_with_gaps_exits_4_and_lists_gaps(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """A verify run with a gap exits 4 and names the gap.

    Mutant killed: gaps printed but exit 0.
    """
    _stub(monkeypatch, requests, _report(gaps=True))

    result = CliRunner().invoke(app, ["labels", "verify", "--tenant", "tenant-a", "-o", "json"])

    assert result.exit_code == 4
    assert json.loads(result.stderr)["error"]["details"]["gaps"] == [
        "points:src_a 1/3",
        "points_mislabelled:src_a 2",
    ]
    assert json.loads(result.stdout)["passed"] is False


def test_verify_without_gaps_exits_zero(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """A clean verify run exits 0.

    Mutant killed: every verify exiting 4, which blocks the release train on a clean run.
    """
    _stub(monkeypatch, requests)

    result = CliRunner().invoke(app, ["labels", "verify", "--tenant", "tenant-a", "-o", "json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout)["passed"] is True


def test_source_filter_says_the_tenant_is_not_verified(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """A run with --source says it cannot verify the tenant.

    Mutant killed: the note left out, so a passed filtered run reads as a verified tenant.
    """
    _stub(monkeypatch, requests, _report(source_ids=("src_a",)))

    result = CliRunner().invoke(
        app, ["labels", "verify", "--tenant", "tenant-a", "--source", "src_a", "-o", "json"]
    )

    assert requests[0].source_ids == ("src_a",)
    assert "does not verify the tenant" in json.loads(result.stdout)["note"]


@pytest.mark.parametrize("sources", [[], ["--source", "a", "--source", "b"]])
def test_after_document_without_exactly_one_source_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest], sources: list[str]
) -> None:
    """Resuming needs one source, so no run starts without it.

    Mutant killed: the cursor applied to every source, which skips their first documents.
    """
    _stub(monkeypatch, requests)

    result = CliRunner().invoke(
        app,
        ["labels", "backfill", "--tenant", "tenant-a", "--after-document", "doc_1", *sources],
    )

    assert result.exit_code == 2
    assert requests == []


def test_progress_lines_label_the_closing_verify_pass(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """The closing pass of APPLY is printed as the verify pass, with IDs and counts only.

    Mutant killed: a progress line that prints the whole page or report, which would put
    more than IDs and counts on stderr, or prints every pass as ``apply``.
    """
    page = PageProgress("tenant-a", "src_a", "doc_3", 2, 1, BackfillMode.APPLY)
    _stub(
        monkeypatch,
        requests,
        pages=(page, PageProgress("tenant-a", "src_a", "doc_3", 0, 0, BackfillMode.VERIFY)),
    )

    result = CliRunner().invoke(app, ["labels", "backfill", "--tenant", "tenant-a", "-o", "json"])

    assert result.stderr.splitlines() == [
        "pass=apply source=src_a after=doc_3 points=2 graph=1",
        "pass=verify source=src_a after=doc_3 points=0 graph=0",
    ]


def test_scope_progress_line_has_no_cursor(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """A source's scope-owned stamp prints its own line, with no cursor and no points.

    Mutant killed: the scope event dropped from the output, so the per-page lines no
    longer add up to the source's row.
    """
    scope = PageProgress("tenant-a", "src_a", None, 0, 101, BackfillMode.APPLY)
    page = PageProgress("tenant-a", "src_a", "doc_3", 2, 716, BackfillMode.APPLY)
    _stub(monkeypatch, requests, pages=(scope, page))

    result = CliRunner().invoke(app, ["labels", "backfill", "--tenant", "tenant-a", "-o", "json"])

    assert result.stderr.splitlines() == [
        "pass=apply source=src_a after=None points=0 graph=101",
        "pass=apply source=src_a after=doc_3 points=2 graph=716",
    ]


def test_a_scope_event_keeps_the_last_finished_page_as_the_resume_point(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ctrl-C after the next source's scope event still names the last finished page.

    Mutant killed: the scope event, which has no cursor, kept as the resume point, so the
    interrupted run prints no hint, against what the upgrade guide promises.
    """
    progress = labels._Progress()
    progress(PageProgress("tenant-a", "src_a", "doc_3", 2, 1, BackfillMode.APPLY))
    progress(PageProgress("tenant-a", "src_b", None, 0, 4, BackfillMode.APPLY))

    progress.print_resume_hint()

    assert capsys.readouterr().err.splitlines()[-1] == (
        "interrupted: resume with --source src_a --after-document doc_3"
    )


def test_a_graph_label_timeout_is_reported_as_a_storage_timeout(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """A timed-out graph label read reaches the operator as a timeout that names its family.

    Mutant killed: the storage timeout reported as ``internal_error`` with exit 1, as an
    untranslated server error is, against the runbook's exit 6.
    """
    timed_out = storage_failure_error(
        StorageFailure.TIMEOUT, _graph_context("graph label count of topology edges")
    )
    _stub(monkeypatch, requests, error=timed_out)

    result = CliRunner().invoke(app, ["labels", "verify", "--tenant", "tenant-a", "-o", "json"])

    error = json.loads(result.stderr)["error"]
    assert result.exit_code == UNAVAILABLE_EXIT
    assert error["code"] != "internal_error"
    assert error["message"] == "falkordb graph label count of topology edges failed: timed out"


def test_a_refused_graph_time_limit_names_the_falkordb_setting(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """FalkorDB refusing the label read limit reaches the operator with the setting to change.

    Mutant killed: the refusal reported as ``internal_error`` with exit 1, which hides that
    FalkorDB's ``TIMEOUT_MAX`` must change, against the runbook's exit 6.
    """
    message = (
        "falkordb graph label count of knowledge nodes failed: FalkorDB TIMEOUT_MAX is "
        "below the 30000 ms label read limit; set TIMEOUT_MAX to 0 or to at least 30000"
    )
    refused = GraphTimeLimitRefusedError(
        message, context=_graph_context("graph label count of knowledge nodes")
    )
    _stub(monkeypatch, requests, error=refused)

    result = CliRunner().invoke(app, ["labels", "verify", "--tenant", "tenant-a", "-o", "json"])

    error = json.loads(result.stderr)["error"]
    assert result.exit_code == UNAVAILABLE_EXIT
    assert error["code"] != "internal_error"
    assert error["message"] == message


@pytest.mark.parametrize(
    "command", [["backfill", "--dry-run"], ["verify"]], ids=["dry_run", "verify"]
)
def test_a_tenant_without_a_collection_or_graph_exits_4_with_how_to_build_them(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest], command: list[str]
) -> None:
    """A store's not-found error becomes a 409 that says ingestion builds what is missing.

    Mutant killed: the not-found error reported as ``internal_error``, or with the old hint
    to rerun the backfill, which creates an empty collection and leaves the points missing.
    """
    _stub(monkeypatch, requests, error=StorageNotFoundError("collection"))

    result = CliRunner().invoke(app, ["labels", *command, "--tenant", "tenant-a", "-o", "json"])

    error = json.loads(result.stderr)["error"]
    assert result.exit_code == 4
    assert error["code"] == "invalid_state"
    assert "no evidence collection or no graph" in error["message"]
    assert "ingest the tenant's sources" in error["message"]


def test_an_unknown_tenant_exits_3_naming_only_the_tenant(
    monkeypatch: pytest.MonkeyPatch, requests: list[LabelBackfillRequest]
) -> None:
    """The runtime's refusal of an unknown tenant reaches the operator as not found, exit 3.

    Mutant killed: the refusal caught together with the store's not-found error, which
    reports a mistyped tenant as a known tenant with nothing ingested (exit 4).
    """
    _stub(monkeypatch, requests, error=HarborNotFoundError("tenant tenant-typo not found"))

    result = CliRunner().invoke(app, ["labels", "verify", "--tenant", "tenant-typo", "-o", "json"])

    error = json.loads(result.stderr)["error"]
    assert result.exit_code == 3
    assert error["code"] == "not_found"
    assert error["message"] == "tenant tenant-typo not found"


def test_labels_commands_are_cli_only_in_the_registry() -> None:
    """The registry lists both commands as CLI-only, so the parity check passes.

    Mutant killed: either command missing from ``CLI_ONLY``, which fails the CLI and HTTP
    parity check for a command that has no route on purpose.
    """
    from harborrag_app.cli.registry import CLI_ONLY

    assert {"labels backfill", "labels verify"} <= set(CLI_ONLY)
