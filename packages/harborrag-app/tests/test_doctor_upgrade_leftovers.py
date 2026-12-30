"""doctor names what an upgrade to 2.1.0 left behind: old settings and wildcard rows.

A removed setting in one of the stack's env files stops that service at its next start, a
renamed one is not read any more, and a row in tenant ``*`` belongs to no tenant. None fails
a check of its own, so doctor warns about each. Every value here is synthetic, and no
warning may show one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app_test_fixtures import MockAppService
from doctor_test_support import project, reachable

from harborrag_app.cli import invoke as cli_runner
from harborrag_app.cli import main as cli
from harborrag_app.cli.exit_codes import USAGE
from harborrag_core.domain.hidden_rows import HiddenRows
from harborrag_runtime.config.checkout import RENAMED_OBJECT_STORE_VARIABLES

pytestmark = [pytest.mark.unit, pytest.mark.acl]

LEAKED_VALUE = "leak-7f3a"
ACCESS_MODE = "HARBORRAG_CORPUS_ACCESS_MODE"
SHARED_TENANT = "HARBORRAG_CORPUS_SHARED_TENANT_ID"
KEY_STORE = "HARBORRAG_MCP_KEY_STORE"
READER_TENANT = "HARBORRAG_MCP_READER_TENANT_ID"
GUIDE = "2.1.0 upgrade guide"
WILDCARD_SECTION = "Remove rows in the wildcard tenant"
STACK_FILES = ("API_ENV_FILE", "MCP_ENV_FILE", "TEMPORAL_ENV_FILE")


@pytest.fixture(autouse=True)
def _checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run each test from a repository checkout whose services all answer."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    (tmp_path / "harborrag.yaml").unlink()
    (tmp_path / "env").mkdir()
    (tmp_path / ".env").rename(tmp_path / "env/.env.models")
    for name in (*STACK_FILES, "DATABASE_ENV_FILE", "HARBORRAG_CONTROL_DB_URL"):
        monkeypatch.delenv(name, raising=False)
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)


def _doctor(capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, dict], str]:
    """Run ``harborrag doctor`` and return its exit code, its checks by name and its output."""
    code = cli.main(["doctor", "-o", "json"])
    output = capsys.readouterr().out
    return code, {check["name"]: check for check in json.loads(output)["checks"]}, output


@pytest.mark.parametrize(
    ("file", "line", "named"),
    [
        ("env/.env.api", ACCESS_MODE, ACCESS_MODE),
        ("env/.env.api", SHARED_TENANT.lower(), SHARED_TENANT),
        ("env/.env.api", "HARBORRAG_AUTH_SECRET", "HARBORRAG_AUTH_SECRET"),
        ("env/.env.mcp", SHARED_TENANT, SHARED_TENANT),
        ("env/.env.mcp", KEY_STORE, KEY_STORE),
        ("env/.env.mcp", READER_TENANT.lower(), READER_TENANT),
        ("env/.env.temporal", ACCESS_MODE, ACCESS_MODE),
    ],
)
def test_doctor_warns_about_a_removed_setting_in_a_stack_env_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], file: str, line: str, named: str
) -> None:
    """The warning names the file, the variable and the guide, and never the value.

    They are all in the detail, because the table prints the hints of failed checks only.

    Kills: a doctor that stays quiet, so the operator learns of the line from a service that
    refuses to start; an exact-case search; one of the three files left out; a warning that
    prints the line.
    """
    (tmp_path / file).write_text(f"{line}={LEAKED_VALUE}\n", encoding="utf-8")

    code, checks, output = _doctor(capsys)

    leftover = checks["removed settings"]
    assert code == 0
    assert leftover["status"] == "warn"
    assert leftover["required"] is False
    assert file in leftover["detail"]
    assert named in leftover["detail"]
    assert GUIDE in leftover["detail"]
    assert LEAKED_VALUE not in output


def test_doctor_names_a_removed_setting_when_the_cli_settings_do_not_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The env files are read even when an exported removed setting stops the CLI's own.

    Kills: the search placed after the settings load, which ends the report early, so the
    operator clears the shell and then meets the same line in the API's file.
    """
    monkeypatch.setenv(ACCESS_MODE, LEAKED_VALUE)
    (tmp_path / "env/.env.api").write_text(f"{ACCESS_MODE}={LEAKED_VALUE}\n", encoding="utf-8")

    code, checks, output = _doctor(capsys)

    assert code == 1
    assert checks["runtime settings"]["status"] == "fail"
    assert checks["removed settings"]["status"] == "warn"
    assert LEAKED_VALUE not in output


def test_doctor_reads_the_env_file_an_override_variable_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``MCP_ENV_FILE`` moves the file doctor reads, as it moves the one dev.sh uses."""
    moved = tmp_path / "moved.env"
    moved.write_text(f"{ACCESS_MODE}={LEAKED_VALUE}\n", encoding="utf-8")
    monkeypatch.setenv("MCP_ENV_FILE", str(moved))

    _, checks, _ = _doctor(capsys)

    assert "moved.env" in checks["removed settings"]["detail"]


def test_doctor_says_when_it_cannot_read_a_stack_env_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file that does not parse is named as unread, without its content.

    Kills: a parse error that ends doctor; an unread file passed over, which reads as clean.
    """
    (tmp_path / "env/.env.api").write_text(f"'{LEAKED_VALUE}\n", encoding="utf-8")

    code, checks, output = _doctor(capsys)

    assert code == 0
    assert "env/.env.api could not be read" in checks["removed settings"]["detail"]
    assert LEAKED_VALUE not in output


def test_doctor_says_when_it_cannot_look_up_a_stack_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A path the system cannot look up is named as unread, not taken for a missing file.

    A link to itself fails for every user. A folder without permission would not stop root.

    Kills: the search for the file placed outside the error handling, so doctor ends with
    a traceback instead of its report; ``Path.is_file``, which answers ``False`` here and,
    from Python 3.14 on, for a folder without permission.
    """
    looping = tmp_path / "looping.env"
    looping.symlink_to(looping)
    monkeypatch.setenv("API_ENV_FILE", str(looping))

    code, checks, _ = _doctor(capsys)

    assert code == 0
    assert "looping.env could not be read" in checks["removed settings"]["detail"]


def test_doctor_finds_a_relative_override_from_below_the_checkout_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A relative ``API_ENV_FILE`` counts from the checkout root, as dev.sh reads it.

    The CLI moves to that root before doctor runs.

    Kills: a doctor that stays in the directory it was started in, where it finds no file
    and says nothing about the one the stack starts with.
    """
    (tmp_path / "env/moved.env").write_text(f"{ACCESS_MODE}={LEAKED_VALUE}\n", encoding="utf-8")
    below = tmp_path / "docs/users"
    below.mkdir(parents=True)
    monkeypatch.setenv("API_ENV_FILE", "env/moved.env")
    monkeypatch.chdir(below)

    _, checks, _ = _doctor(capsys)

    assert "env/moved.env" in checks["removed settings"]["detail"]


def test_doctor_has_no_removed_settings_row_for_clean_env_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A blank line, the MCP settings that still work and missing files give no row.

    Kills: a blank value, as Compose passes on, counted as set; a match on a longer name; a
    warning about the one key store the MCP server still accepts.
    """
    (tmp_path / "env/.env.api").write_text(f"{ACCESS_MODE}=\n{SHARED_TENANT}=  \n")
    (tmp_path / "env/.env.mcp").write_text(
        f"HARBORRAG_MCP_AUTH_MODE=api_key\n{KEY_STORE}=postgres\n"
    )

    _, checks, _ = _doctor(capsys)

    assert "removed settings" not in checks


@pytest.mark.parametrize(("old", "new"), RENAMED_OBJECT_STORE_VARIABLES.items())
def test_doctor_names_a_renamed_object_store_variable_and_its_replacement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], old: str, new: str
) -> None:
    """The warning names the file, the old variable and the new one, and never the value.

    Kills: a doctor that stays quiet about a line nothing reads, so a port or login the
    operator set is ignored without a word; a warning that prints the line.
    """
    (tmp_path / "env/.env.database").write_text(f"{old}={LEAKED_VALUE}\n", encoding="utf-8")

    code, checks, output = _doctor(capsys)

    leftover = checks["renamed settings"]
    assert code == 0
    assert leftover["status"] == "warn"
    assert leftover["required"] is False
    assert "env/.env.database" in leftover["detail"]
    assert f"{old} (now {new})" in leftover["detail"]
    assert GUIDE in leftover["detail"]
    assert LEAKED_VALUE not in output


def test_doctor_says_when_it_cannot_parse_the_database_env_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Kills: a file that may hold an old name passed over because it does not parse."""
    (tmp_path / "env/.env.database").write_text("not an assignment 'x\n", encoding="utf-8")

    _, checks, _ = _doctor(capsys)

    assert "env/.env.database could not be read" in checks["renamed settings"]["detail"]


@pytest.mark.parametrize("database", [None, "MINIO_MCP_PASSWORD=\nRUSTFS_ROOT_USER=harborrag\n"])
def test_doctor_has_no_renamed_settings_row_without_an_old_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], database: str | None
) -> None:
    """Kills: a missing file, a blank old line or a current name counted as a leftover."""
    if database is not None:
        (tmp_path / "env/.env.database").write_text(database, encoding="utf-8")

    _, checks, _ = _doctor(capsys)

    assert "renamed settings" not in checks


def test_doctor_warns_about_rows_in_the_wildcard_tenant(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rows in tenant ``*``, which no listing shows, get a warning with the guide section.

    Kills: a doctor that builds its tenants from the listings alone, which skip these rows,
    so it stays green and silent.
    """

    class _WildcardRows(MockAppService):
        async def tenants_with_data(self) -> list[str]:
            return ["acme"]

        async def hidden_rows(self) -> tuple[HiddenRows, ...]:
            return (HiddenRows("projects", wildcard=2), HiddenRows("ingestion_tasks", wildcard=1))

    monkeypatch.setattr(cli_runner, "runtime_app_service", _WildcardRows)

    code, checks, output = _doctor(capsys)

    wildcard = checks["wildcard tenant"]
    assert code == 0
    assert wildcard["status"] == "warn"
    assert wildcard["required"] is False
    assert WILDCARD_SECTION in wildcard["detail"]
    assert "2 in projects, 1 in ingestion_tasks" in wildcard["detail"]
    assert "unreadable rows" not in checks
    assert json.loads(output)["tenants"] == ["acme"]


def test_doctor_names_the_table_of_a_row_that_fails_validation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row missing from its own tenant's listing gets a warning with its table and count.

    Kills: the count read and dropped, which leaves one log line as the only trace; the row
    reported as a wildcard row, whose instructions would delete nothing.
    """

    class _InvalidRows(MockAppService):
        async def hidden_rows(self) -> tuple[HiddenRows, ...]:
            return (HiddenRows("sources", invalid=1),)

    monkeypatch.setattr(cli_runner, "runtime_app_service", _InvalidRows)

    code, checks, _ = _doctor(capsys)

    unreadable = checks["unreadable rows"]
    assert code == 0
    assert unreadable["status"] == "warn"
    assert unreadable["required"] is False
    assert "1 in sources" in unreadable["detail"]
    assert "wildcard tenant" not in checks


def test_doctor_table_prints_the_hint_of_a_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The table tells the operator where to find the row, as the JSON report does.

    Mutant killed: hints printed for failed checks only, which leaves a count and no way to
    the row.
    """

    class _InvalidRows(MockAppService):
        async def hidden_rows(self) -> tuple[HiddenRows, ...]:
            return (HiddenRows("sources", invalid=1),)

    monkeypatch.setattr(cli_runner, "runtime_app_service", _InvalidRows)
    monkeypatch.setenv("COLUMNS", "200")

    cli.main(["--no-color", "doctor", "-o", "table"])

    assert "→ Look for 'fails validation'" in capsys.readouterr().out


def test_doctor_keeps_the_tenants_it_read_when_the_hidden_row_lookup_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed lookup of hidden rows is a warning of its own beside the tenant list.

    Kills: one error handler for both reads, which drops the list and fails the report over
    an optional check; a failed lookup passed over, which reads as no such rows.
    """

    class _LostLookup(MockAppService):
        async def tenants_with_data(self) -> list[str]:
            return ["acme"]

        async def hidden_rows(self) -> tuple[HiddenRows, ...]:
            raise ConnectionError(LEAKED_VALUE)

    monkeypatch.setattr(cli_runner, "runtime_app_service", _LostLookup)

    code, checks, output = _doctor(capsys)

    assert code == 0
    assert checks["hidden rows"]["status"] == "warn"
    assert "could not be checked" in checks["hidden rows"]["detail"]
    assert json.loads(output)["tenants"] == ["acme"]
    assert LEAKED_VALUE not in output


def test_doctor_has_no_row_warning_without_hidden_rows(capsys: pytest.CaptureFixture[str]) -> None:
    """A control database whose rows can all be listed gives no warning."""
    _, checks, _ = _doctor(capsys)

    assert not {"wildcard tenant", "unreadable rows", "hidden rows"} & set(checks)


def test_doctor_refuses_a_tenant_option(capsys: pytest.CaptureFixture[str]) -> None:
    """``--tenant`` is a usage error, because every check covers the whole install.

    Kills: the option parsed and then ignored, so an operator believes the checks ran for
    the tenant they named.
    """
    assert cli.main(["doctor", "--tenant", "acme"]) == USAGE
    assert "--tenant" in capsys.readouterr().err
