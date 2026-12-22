"""``harborrag me`` shows the local operator, in the same tenant as every other command."""

from __future__ import annotations

import json
import logging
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
