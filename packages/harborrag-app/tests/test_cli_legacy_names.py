"""Old ``source`` and ``ingest`` names fail with a hint; ``retrieve`` and ``topology`` are gone."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from harborrag_app.cli import main as cli
from harborrag_app.cli.commands.legacy import LEGACY

pytestmark = pytest.mark.unit

_COMMANDS_IN_HELP = (
    "me",
    "projects",
    "source-types",
    "connections",
    "ingestions",
    "schedules",
    "failures",
    "settings",
    "chat",
    "doctor",
    "auth",
    "labels",
)


@pytest.fixture(autouse=True)
def _outside_a_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HARBORRAG_PROJECT", raising=False)


@pytest.mark.parametrize(("pair", "replacement"), sorted(LEGACY.items()))
def test_old_name_exits_2_and_names_the_new_command(
    pair: tuple[str, str], replacement: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """An old command name exits 2 and names its replacement."""
    group, action = pair

    code = cli.main([group, action, "demo/jira-main", "--json", "--wait", "-x"])

    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.strip() == (
        f"error: 'harborrag {group} {action}' was renamed; use 'harborrag {replacement}'"
    )


@pytest.mark.parametrize("flag", ["--help", "-h"])
@pytest.mark.parametrize(("pair", "replacement"), sorted(LEGACY.items()))
def test_help_on_an_old_name_prints_the_hint_and_exits_2(
    pair: tuple[str, str], replacement: str, flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Help on an old command name prints the hint and exits 2."""
    group, action = pair

    code = cli.main([group, action, flag])

    captured = capsys.readouterr()
    assert (code, captured.out) == (2, "")
    assert captured.err.strip() == (
        f"error: 'harborrag {group} {action}' was renamed; use 'harborrag {replacement}'"
    )


@pytest.mark.parametrize("flag", [[], ["--help"], ["-h"]], ids=["bare", "--help", "-h"])
@pytest.mark.parametrize(
    ("group", "hint"),
    [
        (
            "source",
            "error: 'harborrag source' was renamed; use 'harborrag connections'"
            " (and 'harborrag ingestions start' for syncs)",
        ),
        ("ingest", "error: 'harborrag ingest' was renamed; use 'harborrag ingestions'"),
    ],
    ids=["source", "ingest"],
)
def test_an_old_group_alone_prints_its_hint_and_exits_2(
    group: str, hint: str, flag: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """An old group alone prints its hint and exits 2."""
    code = cli.main([group, *flag])

    captured = capsys.readouterr()
    assert (code, captured.out) == (2, "")
    assert captured.err.strip() == hint


@pytest.mark.parametrize("argv", [["retrieve", "x"], ["topology", "status"]])
def test_removed_commands_are_unknown(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    """A removed command is unknown."""
    assert cli.main(argv) == 2

    assert "No such command" in capsys.readouterr().err


def test_help_lists_only_the_spec_commands(capsys: pytest.CaptureFixture[str]) -> None:
    """The top-level help lists only the specified commands."""
    assert cli.main(["--help"]) == 0

    out = capsys.readouterr().out
    listed = set(re.findall(r"^│ ([a-z][a-z-]*)\s", out, flags=re.MULTILINE))
    assert listed == set(_COMMANDS_IN_HELP)


def test_no_output_string_names_an_old_command() -> None:
    """No source file prints an old command name outside the legacy table."""
    source = Path(__file__).parents[1] / "src"
    legacy_table = source / "harborrag_app" / "cli" / "commands" / "legacy.py"
    pattern = re.compile(
        r"harborrag (source|ingest) "
        r"|\bingest (run|start|status|wait|watch|pause|resume|cancel)\b"
        r"|\bsource (list|show|add|update|test|sync|remove)\b"
    )

    hits = [
        f"{path}:{number}"
        for path in sorted(source.rglob("*.py"))
        if path != legacy_table
        for number, line in enumerate(path.read_text("utf-8").splitlines(), start=1)
        if pattern.search(line)
    ]

    assert hits == []
