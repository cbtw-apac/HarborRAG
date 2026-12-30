"""``harborrag me`` shows the local operator, in the same tenant as every other command.

A tenant that no tenant record accepts, such as ``*``, is refused before any command opens
its operations.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from cli_fakes import FakeOperations, serving

from harborrag_app.cli import invoke
from harborrag_app.cli import main as cli
from harborrag_app.operations.schemas.connections import ProjectPage

pytestmark = [pytest.mark.unit, pytest.mark.acl]


@pytest.fixture
def fake(cli_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeOperations:
    """Operations double for ``projects list``, with a stack file that names tenant ACME."""
    stack_file = tmp_path / "stack.env"
    stack_file.write_text("HARBORRAG_TENANT_ID=ACME\n", encoding="utf-8")
    monkeypatch.setenv("API_ENV_FILE", str(stack_file))
    monkeypatch.chdir(cli_project)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("HARBORRAG_TENANT_ID", "HARBORRAG_OUTPUT", "HARBORRAG_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(logging.getLogger("harborrag"), "handlers", [])
    operations = FakeOperations(results={"list_projects": ProjectPage(items=[], next_cursor=None)})
    monkeypatch.setattr(invoke, "local_operations", serving(operations))
    return operations


def test_cli_me_shows_the_local_operator(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """Kills: a ``me`` that calls an operation, or one that reports another tenant than the rest."""
    capsys.readouterr()
    assert cli.main(["me", "-o", "json"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert cli.main(["projects", "list", "-o", "json"]) == 0

    [projects] = fake.calls
    assert projects.args[0].tenant_id == "ACME"  # type: ignore[attr-defined]  # the call's Scope
    assert body == {"principal": body["principal"], "tenant_id": "ACME", "mode": "local"}
    assert body["principal"].startswith("cli:")


WILDCARD_RUNS = {
    "me_flag": (["me", "--tenant", "*"], {}),
    "me_environment": (["me"], {"HARBORRAG_TENANT_ID": "*"}),
    "projects_list_flag": (["projects", "list", "--tenant", "*"], {}),
    "projects_list_environment": (["projects", "list"], {"HARBORRAG_TENANT_ID": "*"}),
}
"""Each command run with ``*`` as its tenant: the arguments and the environment it adds."""


@pytest.mark.parametrize("run", sorted(WILDCARD_RUNS))
def test_a_wildcard_tenant_is_refused_before_anything_opens(
    fake: FakeOperations,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    run: str,
) -> None:
    """``*`` from ``--tenant`` or the environment exits 2 as an invalid tenant, opening nothing.

    ``projects list`` reads the control-plane database. ``me`` opens nothing, but it printed
    ``*`` as the tenant it acts in.

    Mutant killed: the CLI's tenant check removed, so ``me`` reports ``*`` and ``projects
    list`` opens the operations for a tenant no record can hold.
    """
    opened: list[str] = []

    @asynccontextmanager
    async def recording() -> AsyncIterator[FakeOperations]:
        opened.append("operations")
        yield fake

    monkeypatch.setattr(invoke, "local_operations", recording)
    arguments, environment = WILDCARD_RUNS[run]
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    capsys.readouterr()

    code = cli.main([*arguments, "-o", "json"])

    captured = capsys.readouterr()
    error = json.loads(captured.err)["error"]
    assert code == 2
    assert captured.out == ""
    assert (error["code"], error["message"]) == (
        "validation_error",
        "tenant_id must name one tenant, not *",
    )
    assert [item["field"] for item in error["details"]] == ["tenant_id"]
    assert opened == []
    assert fake.calls == []
