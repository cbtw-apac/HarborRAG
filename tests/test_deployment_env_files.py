"""How the deployment scripts read an env file, compared with how the CLI reads it.

The shell functions are sourced on their own. ``dev.sh`` runs its command dispatch when it
is sourced, so only the text of its functions is taken.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from harborrag_runtime.config.checkout import checkout_local_source_dir

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
DEV_CHECKS = ROOT / "scripts/deployment/common/dev-checks.sh"
DEV_SCRIPT = ROOT / "scripts/deployment/dev.sh"
SOURCE_DIR_FUNCTIONS = ("disable_local_source_mount", "resolve_local_source_dir")


def _run(checkout: Path, script: str) -> str:
    """Run ``script`` with the shared env-file functions loaded, and return its output."""
    done = subprocess.run(
        ["bash", "-c", f'set -euo pipefail; ROOT_DIR="$1"; source "$2"; {script}', "bash"]
        + [str(checkout), str(DEV_CHECKS)],
        capture_output=True,
        check=True,
        text=True,
    )
    return done.stdout


def _shell_function(name: str) -> str:
    """Return the text of one of ``dev.sh``'s functions."""
    function = re.search(
        rf"^{name}\(\) \{{$.*?^\}}$", DEV_SCRIPT.read_text(encoding="utf-8"), re.M | re.S
    )
    assert function is not None
    return function.group()


def _source_mount(checkout: Path) -> tuple[Path, str]:
    """Return the folder ``dev.sh`` mounts for ``checkout``, and its name below ``/data``."""
    functions = "\n".join(map(_shell_function, SOURCE_DIR_FUNCTIONS))
    printed = _run(
        checkout,
        f"CONNECTOR_ENV_FILE=env/.env.connector\n{functions}\n{SOURCE_DIR_FUNCTIONS[-1]}\n"
        'printf "%s\\n%s" "${HARBORRAG_LOCAL_SOURCE_DIR}" "${HARBORRAG_LOCAL_SOURCE_NAME}"',
    )
    folder, name = printed.split("\n")
    return Path(folder), name


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    """A checkout's connector env file, still empty, beside the folders it may name."""
    for folder in ("docs", "corpus", "my corpus", "env"):
        (tmp_path / folder).mkdir()
    return tmp_path / "env/.env.connector"


@pytest.mark.parametrize(
    ("lines", "folder"),
    [
        pytest.param("LOCAL_SOURCE_PATH=corpus\n", "corpus", id="plain"),
        pytest.param("export LOCAL_SOURCE_PATH=corpus\n", "corpus", id="export"),
        pytest.param("LOCAL_SOURCE_PATH = corpus\n", "corpus", id="spaces-around-equals"),
        pytest.param("  export  LOCAL_SOURCE_PATH =corpus\n", "corpus", id="indented-export"),
        pytest.param('LOCAL_SOURCE_PATH="my corpus"  # note\n', "my corpus", id="quoted-comment"),
        pytest.param("LOCAL_SOURCE_PATH=corpus  # note\n", "corpus", id="comment"),
        pytest.param("LOCAL_SOURCE_PATH=./corpus \r\n", "corpus", id="trailing-space-and-crlf"),
        pytest.param(
            "LOCAL_SOURCE_PATH=docs\nexport LOCAL_SOURCE_PATH=corpus\n", "corpus", id="last-wins"
        ),
    ],
)
def test_dev_script_and_cli_read_one_local_source_folder(
    env_file: Path, lines: str, folder: str
) -> None:
    """The CLI writes the canary files into the folder the script mounts into the workers.

    Mutants killed: the script reading only ``NAME=value``, so it mounts nothing while the
    CLI writes the files; and quotes, comments or trailing spaces kept in the folder's name.
    """
    env_file.write_bytes(lines.encode())
    checkout = env_file.parents[1]

    assert _source_mount(checkout) == (checkout / folder, "sources")
    assert checkout_local_source_dir(checkout, {}) == checkout / folder


@pytest.mark.parametrize(
    "lines",
    [
        pytest.param("# LOCAL_SOURCE_PATH=corpus\n", id="commented-out"),
        pytest.param("OTHER_LOCAL_SOURCE_PATH=corpus\n", id="another-name"),
        pytest.param("export LOCAL_SOURCE_PATH=\n", id="blank"),
    ],
)
def test_dev_script_mounts_nothing_when_no_folder_is_named(env_file: Path, lines: str) -> None:
    """Without a folder the workers get no ``/data/sources``, even beside a real ``docs``.

    Mutants killed: ``docs`` mounted when nothing names a folder; and a commented-out line
    or a longer name read as the setting.
    """
    env_file.write_text(lines, encoding="utf-8")
    checkout = env_file.parents[1]

    assert _source_mount(checkout) == (checkout / "config", "local-source-missing")


@pytest.mark.parametrize(
    ("line", "value"),
    [
        pytest.param("NAME=a b", "a b", id="inner-space"),
        pytest.param("NAME=a#b", "a#b", id="hash-in-value"),
        pytest.param("NAME=p=q==", "p=q==", id="equals-in-value"),
        pytest.param("NAME=' a '", " a ", id="quoted-spaces"),
        pytest.param("NAME= # note", "", id="only-a-comment"),
        pytest.param("exportNAME=a", "", id="no-space-after-export"),
        pytest.param("MY_NAME=a", "", id="longer-name"),
        pytest.param("NAME_FILE=a", "", id="name-prefix"),
    ],
)
def test_env_file_value_keeps_the_value_and_reads_no_other_name(
    env_file: Path, line: str, value: str
) -> None:
    """Accepting more forms changes neither a value nor which line is read.

    Mutants killed: a comment behind a blank value read as the value, so a password is
    never generated; and a name that only ends or starts with the wanted one accepted.
    """
    env_file.write_text(f"{line}\n", encoding="utf-8")

    assert _run(env_file.parents[1], "env_file_value env/.env.connector NAME") == f"{value}\n"


@pytest.mark.parametrize("lines", ["NAME=\n", "export NAME=\n", "NAME=\nexport NAME =\n", "A=1\n"])
def test_generated_value_is_written_once(env_file: Path, lines: str) -> None:
    """A blank value is filled in whatever form its line has, and then stays.

    Mutant killed: only a plain ``NAME=`` line replaced, so a later blank ``export`` line
    still hides the value and every start generates another password.
    """
    env_file.write_text(lines, encoding="utf-8")
    checkout = env_file.parents[1]
    fill = "ensure_generated_value env/.env.connector NAME >/dev/null"
    read = "env_file_value env/.env.connector NAME"

    first = _run(checkout, f"{fill}; {read}")
    second = _run(checkout, f"{fill}; {read}")

    assert re.fullmatch(r"[0-9a-f]{64}\n", first)
    assert second == first


def test_generated_value_never_replaces_one_the_file_exports(env_file: Path) -> None:
    """A password set as ``export NAME=value`` is kept.

    Mutant killed: the exported line not seen, so a second value is appended and wins.
    """
    env_file.write_text("export NAME=chosen\n", encoding="utf-8")

    _run(env_file.parents[1], "ensure_generated_value env/.env.connector NAME")

    assert env_file.read_text(encoding="utf-8") == "export NAME=chosen\n"
