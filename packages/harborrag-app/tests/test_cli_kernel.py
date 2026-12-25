"""The CLI kernel: global options, profiles, output formats, the error envelope and exit codes."""

from __future__ import annotations

import getpass
import io
import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import click
import pytest
import typer
import yaml
from app_test_fixtures import MockAppService
from cli_fakes import FakeOperations, raised_in_temporal_client, serving
from pydantic import BaseModel

from harborrag_app.cli import invoke
from harborrag_app.cli import main as cli
from harborrag_app.cli.exit_codes import exit_code_for
from harborrag_app.cli.globals import (
    ConfigOption,
    Globals,
    OutputOption,
    ProfileOption,
    TenantOption,
    YesOption,
    resolve_globals,
)
from harborrag_app.cli.output import OutputFormat, print_body
from harborrag_app.cli.tenant_guard import confirm_tenant_write
from harborrag_app.cli.views import render
from harborrag_app.operations import Saved
from harborrag_app.operations.schemas.connections import (
    ProjectOut,
    ProjectPage,
    ProjectWriteRequest,
)
from harborrag_core.contracts.errors import HarborConfigurationError, HarborNotFoundError
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE
from harborrag_runtime.application import AppResponse
from harborrag_runtime.application.composition import selection
from harborrag_runtime.config.connectors.models.spec import ConnectionValidationError, FieldIssue
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = pytest.mark.unit

_STAMP = datetime(2026, 11, 10, tzinfo=UTC)
_PROJECT = ProjectOut(
    project_id="harborrag-workspace",
    tenant_id="DEMO",
    project_name="HarborRAG workspace",
    project_description=None,
    connection_count=0,
    document_count=0,
    created_at=_STAMP,
    updated_at=_STAMP,
)
_PAGE = ProjectPage(items=[_PROJECT], next_cursor=None)
_TRACE = re.compile(r" \(trace [0-9a-f]{8}…\)$")


@pytest.fixture(autouse=True)
def _hermetic(cli_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run inside the project, with no real profile file, environment or stale log stream.

    The CLI's log handler outlives a test, still writing to that test's captured stderr; an
    empty handler list makes ``main()`` attach a fresh one to this test's stream.
    """
    monkeypatch.chdir(cli_project)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in (
        "HARBORRAG_TENANT_ID",
        "HARBORRAG_OUTPUT",
        "HARBORRAG_PROFILE",
        "HARBORRAG_LOG_LEVEL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(logging.getLogger("harborrag"), "handlers", [])


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeOperations:
    """Fake CLI operations standing in for the local ones, with a project page and a save result."""
    operations = FakeOperations(
        results={"list_projects": _PAGE, "put_project": Saved(_PROJECT, "e1", created=True)}
    )
    monkeypatch.setattr(invoke, "local_operations", serving(operations))
    return operations


def _config(tmp_path: Path, profiles: dict[str, Any]) -> str:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"profiles": profiles}), encoding="utf-8")
    return str(path)


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_a_command_prints_the_body_as_json_for_the_cli_principal(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """A command prints JSON and calls the operation as the local CLI owner of DEFAULT only.

    Mutant killed: the CLI principal still holding ``*``, which reads as every tenant.
    """
    code, out, _ = _run(capsys, "projects", "list", "-o", "json")

    assert code == 0
    assert ProjectPage.model_validate_json(out) == _PAGE
    [call] = fake.calls
    scope = call.args[0]
    principal = scope.principal  # type: ignore[attr-defined]  # the call's Scope
    assert (principal.subject, principal.role, principal.tenant_ids) == (
        f"cli:{getpass.getuser()}",
        "owner",
        frozenset({"DEFAULT"}),
    )
    assert scope.tenant_id == "DEFAULT"  # type: ignore[attr-defined]  # the call's Scope


def test_a_command_prints_json_when_stdout_is_not_a_terminal(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """When stdout is not a terminal, a command prints JSON by default."""
    code, out, _ = _run(capsys, "projects", "list")

    assert code == 0
    assert json.loads(out) == _PAGE.model_dump(mode="json")


def test_output_from_the_environment_beats_the_profile_and_the_flag_beats_both(
    fake: FakeOperations,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The environment output format overrides the profile's, and -o overrides both."""
    config = _config(tmp_path, {"default": {"output": "json"}})
    monkeypatch.setenv("HARBORRAG_OUTPUT", "yaml")

    _, from_environment, _ = _run(capsys, "projects", "list", "--config", config)
    _, from_flag, _ = _run(capsys, "projects", "list", "--config", config, "-o", "table")

    assert not from_environment.startswith("{")
    assert yaml.safe_load(from_environment) == _PAGE.model_dump(mode="json")
    assert "harborrag-workspace" in from_flag
    assert not from_flag.startswith(("{", "items:"))


def test_a_profile_with_an_api_url_waits_for_remote_mode(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A profile with an API URL exits 2, saying remote mode is for v2.1.0."""
    config = _config(tmp_path, {"default": {"api_url": "https://harborrag.example.com"}})

    code, _, err = _run(capsys, "projects", "list", "--config", config)

    assert code == 2
    assert "v2.1.0" in err
    assert fake.calls == []


def test_an_unknown_profile_is_a_usage_error(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """An unknown profile exits 2, with or without a config file, and calls no operation."""
    config = _config(tmp_path, {"default": {"tenant": "DEMO"}})

    in_file, _, _ = _run(capsys, "projects", "list", "--config", config, "--profile", "staging")
    without_file, _, _ = _run(capsys, "projects", "list", "--profile", "staging")

    assert (in_file, without_file) == (2, 2)
    assert fake.calls == []


@pytest.mark.acl
@pytest.mark.parametrize(
    "case",
    [
        pytest.param(("flag", "acme\x1b[31m"), id="flag-escape"),
        pytest.param(("flag", " acme "), id="flag-padded"),
        pytest.param(("environment", "acme\n"), id="environment-line-break"),
        pytest.param(("profile", "acme\x00"), id="profile-nul"),
        pytest.param(("profile", "acme\u200b"), id="profile-zero-width-space"),
    ],
)
def test_a_tenant_with_a_refused_character_is_refused_before_any_operation(
    fake: FakeOperations,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, str],
) -> None:
    """A tenant from the flag, the environment or a profile gets the core tenant rule.

    Each is a validation error on ``tenant_id`` that exits 2 before any operation, so a NUL
    from a profile is the caller's error, not a key store that PostgreSQL answers as
    unreachable.

    Mutants killed: the CLI tenant passed on unchecked, which ran the operation with it; a
    padded tenant stripped, where the API refuses it.
    """
    source, tenant = case
    argv = ["projects", "list"]
    if source == "flag":
        argv += ["--tenant", tenant]
    elif source == "environment":
        monkeypatch.setenv("HARBORRAG_TENANT_ID", tenant)
    else:
        argv += ["--config", _config(tmp_path, {"default": {"tenant": tenant}})]

    code, _, err = _run(capsys, *argv, "-o", "json")

    error = json.loads(err)["error"]
    assert code == 2
    assert (error["code"], error["message"]) == ("validation_error", TENANT_ID_CHARACTER_MESSAGE)
    assert [item["field"] for item in error["details"]] == ["tenant_id"]
    assert fake.calls == []


def test_a_missing_resource_prints_one_error_line_and_exits_3(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """A not-found error prints one error line with the trace ID, nothing on stdout, and exits 3."""
    fake.errors["list_projects"] = HarborNotFoundError("connection default/x not found")

    code, out, err = _run(capsys, "projects", "list", "-o", "table")

    assert code == 3
    assert out == ""
    assert err.startswith("error 404 not_found: connection default/x not found (trace ")
    assert _TRACE.search(err.strip())


def test_json_mode_prints_the_http_error_envelope(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """With -o json an error prints the HTTP error envelope with a trace ID."""
    fake.errors["list_projects"] = HarborNotFoundError("connection default/x not found")

    code, _, err = _run(capsys, "projects", "list", "-o", "json")
    error = json.loads(err)["error"]

    assert code == 3
    assert error["code"] == "not_found"
    assert error["message"] == "connection default/x not found"
    assert error["details"] is None
    assert re.fullmatch(r"[0-9a-f]{32}", error["trace_id"])


def test_field_issues_follow_the_message_and_exit_2(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """A validation error appends each field issue to its message and exits 2."""
    issue = FieldIssue("config.source_path", "must be inside /data/sources")
    fake.errors["list_projects"] = ConnectionValidationError([issue])

    code, _, err = _run(capsys, "projects", "list", "-o", "table")

    assert code == 2
    assert err.startswith("error 422 validation_error: ")
    assert _TRACE.sub("", err.strip()).endswith(
        "; config.source_path: must be inside /data/sources"
    )


def test_a_lost_temporal_connection_is_unavailable_and_exits_6(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lost Temporal connection exits 6 with dependency_unavailable and no traceback."""
    fake.errors["list_projects"] = raised_in_temporal_client()

    code, _, err = _run(capsys, "projects", "list", "-o", "table")

    assert code == 6
    assert err.startswith("error 503 dependency_unavailable: ")
    assert "Traceback" not in err


probe = typer.Typer()


@probe.command()
def _put_project(
    *,
    tenant: TenantOption = None,
    output: OutputOption = None,
    profile: ProfileOption = None,
    config: ConfigOption = None,
    yes: YesOption = False,
) -> None:
    resolved = resolve_globals(
        tenant=tenant,
        output=output,
        profile=profile,
        config=config,
        yes=yes,
        environ=os.environ,
        stdout_is_tty=False,
    )
    body = ProjectWriteRequest(project_name="HarborRAG workspace")
    invoke.run_operation(
        "put_project",
        lambda operations, scope: operations.put_project(
            scope, "harborrag-workspace", body, if_match=None, if_none_match=None
        ),
        globals=resolved,
        write=True,
    )


def _probe(*argv: str) -> int:
    try:
        probe(args=list(argv), prog_name="harborrag")
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    return 0


def test_a_first_write_into_an_empty_tenant_needs_yes_without_a_terminal(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """A first write into an empty tenant exits 2 asking for --yes when there is no terminal."""
    fake.has_data = False

    code = _probe("--tenant", "DEMO")

    assert code == 2
    assert "Tenant `DEMO` has no data yet; pass --yes to create it." in capsys.readouterr().err
    assert (fake.tenant_checks, fake.calls) == (["DEMO"], [])


@pytest.mark.parametrize(("has_data", "argv"), [(False, ["--yes"]), (True, [])])
def test_a_write_runs_with_yes_or_into_a_tenant_with_data(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], *, has_data: bool, argv: list[str]
) -> None:
    """A write runs when --yes is given or the tenant already has data."""
    fake.has_data = has_data

    code = _probe("--tenant", "DEMO", *argv)

    assert code == 0
    assert [call.operation_id for call in fake.calls] == ["put_project"]
    assert json.loads(capsys.readouterr().out)["project_id"] == "harborrag-workspace"


@pytest.mark.asyncio
async def test_declining_the_new_tenant_prompt_aborts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answering no to the new-tenant prompt aborts the command."""
    monkeypatch.setattr("sys.stdin", io.StringIO("n\n"))

    with pytest.raises(click.exceptions.Abort):
        await confirm_tenant_write(
            FakeOperations(has_data=False),  # type: ignore[arg-type]
            "DEMO",
            yes=False,
            interactive=True,
        )


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (200, 0),
        (202, 0),
        (404, 3),
        (409, 4),
        (412, 4),
        (400, 2),
        (413, 2),
        (422, 2),
        (501, 2),
        (401, 5),
        (403, 5),
        (429, 6),
        (503, 6),
        (504, 6),
        (500, 1),
    ],
)
def test_exit_code_for_maps_each_status(status: int, code: int) -> None:
    """The CLI maps each HTTP status class to its documented process exit code."""
    assert exit_code_for(status) == code


def _resolve(tmp_path: Path, environ: dict[str, str], **flags: object) -> Globals:
    config = tmp_path / "config.yaml"
    config.write_text(
        yaml.safe_dump({"profiles": {"default": {"tenant": "engineering", "output": "yaml"}}}),
        encoding="utf-8",
    )
    options: dict[str, Any] = {"tenant": None, "output": None, "profile": None, "yes": False}
    return resolve_globals(**(options | flags), config=config, environ=environ, stdout_is_tty=True)


def test_tenant_takes_the_flag_then_the_environment_then_the_profile(tmp_path: Path) -> None:
    """The tenant comes from the flag, then the environment, then the profile."""
    environ = {"HARBORRAG_TENANT_ID": "DEMO"}

    assert _resolve(tmp_path, environ, tenant="acme").tenant == "acme"
    assert _resolve(tmp_path, environ).tenant == "DEMO"
    assert _resolve(tmp_path, {}).tenant == "engineering"
    assert _resolve(tmp_path, {}).output is OutputFormat.YAML


@pytest.mark.unit
def test_the_stack_tenant_is_the_last_default_before_the_literal(tmp_path: Path) -> None:
    """The stack tenant applies only when no flag, environment or profile sets one."""
    assert _resolve(tmp_path, {}, stack_tenant="ACME").tenant == "engineering"
    assert _resolve(tmp_path, {"HARBORRAG_TENANT_ID": "DEMO"}, stack_tenant="ACME").tenant == "DEMO"
    unprofiled = resolve_globals(
        tenant=None,
        output=None,
        profile=None,
        config=None,
        yes=False,
        environ={},
        stack_tenant="ACME",
        stdout_is_tty=True,
    )
    assert unprofiled.tenant == "ACME"


def test_tenant_and_output_fall_back_to_the_built_in_defaults() -> None:
    """With nothing set, the tenant is DEFAULT, the output a table and the profile default."""
    resolved = resolve_globals(
        tenant=None,
        output=None,
        profile=None,
        config=None,
        yes=False,
        environ={},
        stdout_is_tty=True,
    )

    assert (resolved.tenant, resolved.output, resolved.profile) == (
        "DEFAULT",
        OutputFormat.TABLE,
        "default",
    )


def test_an_unknown_output_in_the_environment_is_a_usage_error(tmp_path: Path) -> None:
    """An unknown HARBORRAG_OUTPUT value is a usage error naming the variable."""
    with pytest.raises(click.UsageError, match="HARBORRAG_OUTPUT"):
        _resolve(tmp_path, {"HARBORRAG_OUTPUT": "xml"})


def test_table_mode_lists_identifiers_and_the_next_cursor(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Table output shows each project's ID and name and ends with a hint for the next cursor."""
    page = {"items": [_PROJECT.model_dump(mode="json")], "next_cursor": "c2"}

    print_body("list_projects", page, output=OutputFormat.TABLE)
    out = capsys.readouterr().out

    assert "harborrag-workspace" in out
    assert "HarborRAG workspace" in out
    assert out.strip().endswith("More: --cursor c2")


def test_table_mode_shows_a_stored_secret_by_its_last_four_characters(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Table output shows a stored secret only as set with its last four characters."""
    secret = {"set": True, "last4": "0001", "updated_at": None, "from": "stored"}

    render("get_connection", {"name": "Engineering Jira", "credentials": {"api_token": secret}})
    out = capsys.readouterr().out

    assert "api_token: set ****0001" in out
    assert "stored" not in out


def test_an_empty_body_prints_done_only_in_table_mode(capsys: pytest.CaptureFixture[str]) -> None:
    """An empty response body prints Done only in table mode and nothing in JSON mode."""
    print_body("delete_project", None, output=OutputFormat.JSON)
    print_body("delete_project", None, output=OutputFormat.TABLE)

    assert capsys.readouterr().out == "Done.\n"


class _Unready(MockAppService):
    def health(self) -> AppResponse:
        return AppResponse(ok=False, data={}, error="control-plane migrations failed")


def test_a_command_runs_the_real_operation_over_the_built_service(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A command runs the real operation over the built service and lists source types."""
    monkeypatch.setattr(invoke, "runtime_app_service", MockAppService)

    code, out, err = _run(capsys, "source-types", "list", "--tenant", "DEMO")

    assert code == 0, err
    assert "jira" in {item["source_type"] for item in json.loads(out)["items"]}


def test_a_command_closes_its_service_and_prints_the_result_when_that_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The service is closed after the operation, and a close that fails still exits 0.

    Kills the mutant that never closes the service, which leaves its database pools open.
    """
    closed: list[str] = []

    class _FailsToClose(MockAppService):
        async def aclose(self) -> None:
            closed.append("app service")
            raise RuntimeError("the pool is already gone")

    monkeypatch.setattr(invoke, "runtime_app_service", _FailsToClose)

    code, out, err = _run(capsys, "source-types", "list", "--tenant", "DEMO")

    assert (code, closed) == (0, ["app service"]), err
    assert "jira" in {item["source_type"] for item in json.loads(out)["items"]}


def test_an_unready_control_plane_is_one_unavailable_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unready control plane prints one dependency_unavailable line and exits 6."""
    monkeypatch.setattr(invoke, "runtime_app_service", _Unready)

    code, _, err = _run(capsys, "projects", "list", "-o", "table")

    assert code == 6
    assert err.startswith("error 503 dependency_unavailable: Control plane is not ready")
    assert err.count("\n") == 1


def test_an_internal_error_is_the_only_thing_on_stderr(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unexpected error prints only an internal_error envelope on stderr and exits 1."""
    fake.errors["list_projects"] = ValueError("boom")

    code, _, err = _run(capsys, "projects", "list", "-o", "json")

    assert code == 1
    assert json.loads(err)["error"]["code"] == "internal_error"


_COMPOSITION = logging.getLogger("harborrag.runtime.composition.control_plane")


def _unready_after_a_runtime_error() -> MockAppService:
    _COMPOSITION.error("Control-plane migrations failed database_scheme=postgresql")
    return _Unready()


def _unconfigured() -> MockAppService:
    _COMPOSITION.error("Control-plane database is ahead of this build")
    raise HarborConfigurationError("HARBORRAG_SECRETS_ENCRYPTION_KEY must be set")


class _DatabaseSettings(BaseModel):
    control_db_port: int


def _invalid_settings() -> MockAppService:
    _DatabaseSettings.model_validate({"control_db_port": "postgresql://u:secret@h/db"})
    raise AssertionError("the settings validated")


def _broken() -> MockAppService:
    raise RuntimeError("composition broke at postgresql://u:secret@h/db")


_INVALID_PORT = (
    "control_db_port: Input should be a valid integer, unable to parse string as an integer"
)
_REMOVED_ACCESS_SETTING = (
    "Value error, HARBORRAG_CORPUS_SHARED_TENANT_ID was removed in 2.1.0; tenant access now "
    "comes only from group grants. Unset it; see 'Remove the shared-tenant settings' in the "
    "2.1.0 upgrade guide"
)


@pytest.mark.parametrize(
    ("factory", "expected"),
    [
        (
            _unready_after_a_runtime_error,
            (6, "dependency_unavailable", f"{invoke.CONTROL_PLANE_NOT_READY}{invoke.DEBUG_HINT}"),
        ),
        (_unconfigured, (1, "internal_error", "HARBORRAG_SECRETS_ENCRYPTION_KEY must be set")),
        (_invalid_settings, (1, "internal_error", _INVALID_PORT)),
        (_broken, (1, "internal_error", f"Internal server error{invoke.DEBUG_HINT}")),
    ],
)
def test_a_failed_local_setup_prints_one_envelope_that_says_what_to_fix(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    factory: Callable[[], MockAppService],
    expected: tuple[int, str, str],
) -> None:
    """A failed local setup prints one error envelope for its cause, with no secret."""
    monkeypatch.setattr(invoke, "runtime_app_service", factory)

    code, _, err = _run(capsys, "projects", "list", "-o", "json")
    error = json.loads(err)["error"]

    assert (code, error["code"], error["message"]) == expected
    assert "secret" not in err


def test_the_renamed_tenant_variable_is_named_in_the_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The old tenant variable exits 1 with an error naming the new one, in both modes."""
    monkeypatch.setenv("HARBORRAG_INGESTION_TENANT_ID", "acme")

    json_code, _, json_err = _run(capsys, "projects", "list", "-o", "json")
    table_code, _, table_err = _run(capsys, "projects", "list", "-o", "table")
    error = json.loads(json_err)["error"]

    assert (json_code, table_code) == (1, 1)
    assert "HARBORRAG_INGESTION_TENANT_ID was renamed to HARBORRAG_TENANT_ID" in error["message"]
    assert table_err.startswith("error 500 internal_error: ")
    assert "renamed to HARBORRAG_TENANT_ID" in table_err
    assert table_err.count("\n") == 1


@pytest.mark.acl
def test_cli_refuses_a_removed_access_setting_naming_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A removed access variable exported before the CLI starts stops it before any database.

    The variable holds a secret-looking value, and the envelope names only the variable.

    Kills: a CLI that builds its own settings object without the start-up guard, composes
    and migrates before refusing, or drops the variable while it starts up; a refusal that
    echoes the value.
    """
    composed: list[RuntimeSettings] = []
    compose = selection._app_service_from

    def recording_compose(settings: RuntimeSettings) -> object:
        """Record a composition, then compose as the real function does."""
        composed.append(settings)
        return compose(settings)

    monkeypatch.setattr(selection, "_app_service_from", recording_compose)
    monkeypatch.setenv("HARBORRAG_CORPUS_SHARED_TENANT_ID", "secret-tenant")

    code, _, err = _run(capsys, "projects", "list", "-o", "json")

    assert code == 1, err
    error = json.loads(err)["error"]
    assert (error["code"], error["message"]) == ("internal_error", _REMOVED_ACCESS_SETTING)
    assert "secret" not in err
    assert composed == []
    assert list(tmp_path.rglob("*.db")) == []


def test_a_run_from_a_project_subdirectory_leaves_stderr_to_the_error(
    fake: FakeOperations,
    capsys: pytest.CaptureFixture[str],
    cli_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running from a project subdirectory prints only the error on stderr, with no extra output."""
    (cli_project / "sub").mkdir()
    monkeypatch.chdir(cli_project / "sub")
    fake.errors["list_projects"] = HarborNotFoundError("connection default/x not found")

    code, _, err = _run(capsys, "projects", "list", "-o", "json")

    assert code == 3
    assert json.loads(err)["error"]["code"] == "not_found"


def test_debug_logging_shows_the_cause_of_a_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With debug logging a failure also prints its traceback and cause before the error line."""
    monkeypatch.setenv("HARBORRAG_LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(invoke, "runtime_app_service", _unconfigured)

    code, _, err = _run(capsys, "projects", "list", "-o", "table")

    assert code == 1
    assert "Control-plane database is ahead of this build" in err
    assert "Traceback" in err
    assert "HarborConfigurationError: HARBORRAG_SECRETS_ENCRYPTION_KEY must be set" in err
    assert err.splitlines()[-1].startswith("error 500 internal_error: ")


def test_a_success_still_prints_the_warnings_it_logged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A successful command still prints the warnings logged while building the service."""

    def warned() -> MockAppService:
        _COMPOSITION.warning("Control-plane schema check skipped")
        return MockAppService()

    monkeypatch.setattr(invoke, "runtime_app_service", warned)

    code, out, err = _run(capsys, "source-types", "list", "-o", "json")

    assert code == 0
    assert json.loads(out)["items"]
    assert "Control-plane schema check skipped" in err


@pytest.mark.parametrize(
    ("argv", "suggestion"),
    [(("chatt",), "'chat'"), (("projects", "lst"), "'list'")],
)
def test_a_mistyped_command_prints_the_suggestion_once(
    argv: tuple[str, ...], suggestion: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mistyped command exits 2 and prints one Did you mean suggestion."""
    code, _, err = _run(capsys, *argv)

    assert code == 2
    assert err.count("Did you mean") == 1
    assert f"Did you mean {suggestion}?" in err
