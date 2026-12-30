"""``harborrag acl canary-reset``: its guard, its keys file and what it prints."""

from __future__ import annotations

import errno
import getpass
import json
import os
import stat
import tempfile
from collections.abc import AsyncIterator, Collection, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from unittest.mock import Mock

import pytest
from canary_stack import Stack, deny_creation, hermetic_cli
from pydantic import SecretStr

from harborrag_app.cli import invoke
from harborrag_app.cli import main as cli
from harborrag_app.cli.acl_canary_sink import CANARY_FOLDER, OperationsSourceSink
from harborrag_app.cli.commands import acl
from harborrag_core.contracts.errors import (
    CanaryRefusal,
    CanaryResetRefusedError,
    HarborConfigurationError,
    HarborUnavailableError,
)
from harborrag_core.ports.canary import CanarySourceSink
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.canary_corpus import CANARY_CORPUS, TENANT_A, TENANT_B
from harborrag_engine.security import CanaryResetResult, CanarySnapshot
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.security import access_operations

pytestmark = [pytest.mark.unit, pytest.mark.acl]

_SECRET_PREFIX = "hrk_"
_OLD_KEYS = '{"version": 1, "keys": {"eng.user": "hrk_old_secret"}}\n'
_FAILED_SOURCE = "canary source employees: ingestion ing_4 ended failed with 0 failed items"
_STARTED = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
_UNWRITABLE = PermissionError(errno.EACCES, "Permission denied", "/hidden/.probe-name")
_POSTGRES_URL = "postgresql+asyncpg://u:p@127.0.0.1:1/never"
_SNAPSHOT = CanarySnapshot(
    users=frozenset({"acl.admin@example.com"}),
    groups=frozenset({(TENANT_A, "ACL-Admins")}),
    memberships=frozenset(),
    grants=frozenset(),
    active_keys=frozenset(),
    sources=frozenset({(TENANT_A, "canary-project-a", "employees")}),
)


def _result() -> CanaryResetResult:
    return CanaryResetResult(
        keys=MappingProxyType(
            {
                key.name: SecretStr(f"{_SECRET_PREFIX}{index}x")
                for index, key in enumerate(CANARY_CORPUS.keys)
            }
        ),
        admin_keys=MappingProxyType(
            {
                TenantId(TENANT_B): SecretStr("hrk_admin_b"),
                TenantId(TENANT_A): SecretStr("hrk_admin_a"),
            }
        ),
        project_ids=MappingProxyType({p.key: ProjectId(p.key) for p in CANARY_CORPUS.projects}),
        source_ids=MappingProxyType(
            {s.key: SourceId(f"src_{s.key}") for s in CANARY_CORPUS.sources}
        ),
        snapshot=_SNAPSHOT,
    )


@dataclass
class _Reset:
    """A stand-in for ``reset_canary`` that records each call and answers as set.

    Attributes:
        failure: Raised instead of returning, when set.
        unclosed: Close errors the outcome names, as type names.
        calls: Settings, sink, operator and tenants of each call.
    """

    failure: BaseException | None = None
    unclosed: tuple[str, ...] = ()
    calls: list[tuple[RuntimeSettings, CanarySourceSink, str, Collection[str] | None]] = field(
        default_factory=list
    )

    async def __call__(
        self,
        settings: RuntimeSettings,
        sink: CanarySourceSink,
        *,
        operator: str,
        tenants: Collection[str] | None = None,
    ) -> access_operations.CanaryResetOutcome:
        self.calls.append((settings, sink, operator, tenants))
        if self.failure is not None:
            raise self.failure
        return access_operations.CanaryResetOutcome(_result(), self.unclosed)


@dataclass
class _Served:
    """Whether the command opened the local operations.

    Attributes:
        opened: Times the operations were opened.
        settings: Settings the CLI used for the local stack.
    """

    opened: int = 0
    settings: RuntimeSettings | None = None


@pytest.fixture(autouse=True)
def _hermetic(cli_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_cli(cli_project, tmp_path / "home", monkeypatch)
    monkeypatch.setattr(acl, "utc_now", lambda: _STARTED)


@pytest.fixture
def reset(monkeypatch: pytest.MonkeyPatch) -> _Reset:
    """The recording stand-in, put in place of the runtime reset."""
    stand_in = _Reset()
    monkeypatch.setattr(access_operations, "reset_canary", stand_in)
    return stand_in


@pytest.fixture
def served(cli_project: Path, monkeypatch: pytest.MonkeyPatch) -> _Served:
    """Local operations of an empty stack, which record being opened."""
    record = _Served()

    @asynccontextmanager
    async def local_operations(*, settings: RuntimeSettings) -> AsyncIterator[Stack]:
        record.opened += 1
        record.settings = settings
        yield Stack(cli_project / "docs")

    monkeypatch.setattr(invoke, "local_operations", local_operations)
    return record


@pytest.fixture
def umask() -> Iterator[None]:
    """Run with the common umask 022, under which a plain new file is world-readable."""
    previous = os.umask(0o022)
    yield
    os.umask(previous)


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(["acl", "canary-reset", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _error_message(err: str) -> str:
    """Return the JSON error envelope's message, skipping warning lines before it."""
    envelope = json.loads(err[err.index("{\n") :])
    message = envelope["error"]["message"]
    assert isinstance(message, str)
    return message


def _keys_file(root: Path) -> Path:
    return root / ".harborrag" / "acl-canary" / "keys.json"


def _leftovers(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.glob(".keys-*"))


def _refusing_mkstemp(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """Make ``tempfile.mkstemp`` fail in ``folder`` as an unwritable folder does."""
    real = tempfile.mkstemp

    def mkstemp(
        *, suffix: str | None = None, prefix: str | None = None, dir: str | Path | None = None
    ) -> tuple[int, str]:
        if dir is not None and Path(dir).resolve() == folder.resolve():
            raise _UNWRITABLE
        return real(suffix=suffix, prefix=prefix, dir=dir)

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)


def _checkout(root: Path, api_env: str | None = None) -> Path:
    """Make ``root`` a repo checkout that mounts ``docs``, with an optional API env file."""
    (root / "config" / "sources").mkdir(parents=True)
    (root / "config" / "sources" / "connectors.yaml").write_text(
        "version: 1\nconnectors: {}\n", encoding="utf-8"
    )
    (root / "docs").mkdir(exist_ok=True)
    (root / "env").mkdir(exist_ok=True)
    (root / "env" / ".env.connector").write_text("LOCAL_SOURCE_PATH=./docs\n", encoding="utf-8")
    if api_env is not None:
        (root / "env" / ".env.api").write_text(api_env, encoding="utf-8")
    return root


def test_canary_reset_without_yes_exits_2_and_resets_nothing(
    reset: _Reset, served: _Served, cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without ``--yes`` the command exits 2 before it opens or writes anything.

    Mutant killed: ``--yes`` not required, so the reset revokes every key unasked.
    """
    code, _, err = _run(capsys)

    assert code == 2
    assert "--yes" in err
    assert (reset.calls, served.opened) == ([], 0)
    assert not (cli_project / ".harborrag").exists()


@pytest.mark.parametrize("output", ["table", "json"])
@pytest.mark.usefixtures("umask")
def test_canary_reset_writes_a_0600_keys_file_and_prints_no_secret(
    reset: _Reset,
    served: _Served,
    cli_project: Path,
    capsys: pytest.CaptureFixture[str],
    output: str,
) -> None:
    """The raw keys reach only the keys file, which only its owner can read.

    The file holds each key under its own name, and each sink ID under its own key.
    Mutants killed: a raw key printed in the body, a keys file created with the umask's
    mode, keys swapped between names, source IDs replaced by source keys, and project
    IDs left out.
    """
    code, out, err = _run(capsys, "--yes", "-o", output)

    keys_file = _keys_file(cli_project)
    expected = _result()
    assert code == 0, err
    assert _SECRET_PREFIX not in out + err
    assert stat.S_IMODE(keys_file.stat().st_mode) == 0o600
    assert json.loads(keys_file.read_text(encoding="utf-8")) == {
        "version": 1,
        "environment": "dev",
        "issued_at": "2026-12-01T09:30:00+00:00",
        "expires_at": "2026-12-08T09:30:00+00:00",
        "tenants": [TENANT_A, TENANT_B],
        "keys": {name: key.get_secret_value() for name, key in expected.keys.items()},
        "admin_keys": {TENANT_A: "hrk_admin_a", TENANT_B: "hrk_admin_b"},
        "project_ids": dict(expected.project_ids),
        "source_ids": dict(expected.source_ids),
        "snapshot": _SNAPSHOT.digest(),
    }
    assert str(keys_file) in out and _SNAPSHOT.digest() in out


def test_canary_reset_summary_names_tenants_counts_file_and_snapshot(
    reset: _Reset, served: _Served, cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The JSON body holds the tenants, counts, keys file and digest, and nothing else."""
    code, out, _ = _run(capsys, "--yes", "-o", "json")

    assert code == 0
    assert json.loads(out) == {
        "tenants": [TENANT_A, TENANT_B],
        "counts": {"keys": 6, "admin_keys": 2, "project_ids": 3, "source_ids": 6},
        "keys_file": str(_keys_file(cli_project)),
        "snapshot": _SNAPSHOT.digest(),
    }


def test_canary_reset_drives_the_stack_as_the_reset_operator(
    reset: _Reset,
    served: _Served,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One reset runs over the local operations, for every tenant, as the CLI user.

    The operator string tells a reset from a manual key reissue in the audit log.
    """
    monkeypatch.setenv("HARBORRAG_TENANT_ID", "unused\n")
    code, _, _ = _run(capsys, "--yes", "-o", "json")

    [(settings, sink, operator, tenants)] = reset.calls
    assert code == 0
    assert served.opened == 1
    assert served.settings is settings
    assert isinstance(sink, OperationsSourceSink)
    assert operator == f"canary-reset:cli:{getpass.getuser()}"
    assert (settings.env, tenants) == ("dev", None)


def test_second_run_replaces_the_keys_file_atomically(
    reset: _Reset, served: _Served, cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A second run replaces the keys file, owner-only, and leaves no temp file.

    Mutant killed: a writer that refuses an existing file, such as the bootstrap secret
    file's create-only writer or its destination check, fails every run after the first.
    """
    keys_file = _keys_file(cli_project)
    keys_file.parent.mkdir(parents=True)
    keys_file.write_text(_OLD_KEYS, encoding="utf-8")
    keys_file.chmod(0o644)

    code, _, err = _run(capsys, "--yes", "-o", "json")

    assert code == 0, err
    assert stat.S_IMODE(keys_file.stat().st_mode) == 0o600
    assert "hrk_old_secret" not in keys_file.read_text(encoding="utf-8")
    assert _leftovers(keys_file.parent) == []


def test_failed_replace_keeps_the_old_keys_file(
    reset: _Reset,
    served: _Served,
    cli_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed rename keeps the old file, removes the temp file and says to rerun.

    Mutant killed: the writer leaves its temporary file, holding raw keys, behind.
    """
    keys_file = _keys_file(cli_project)
    keys_file.parent.mkdir(parents=True)
    keys_file.write_text(_OLD_KEYS, encoding="utf-8")

    def refuse(source: object, target: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(acl.os, "replace", refuse)

    code, out, err = _run(capsys, "--yes", "-o", "table")

    assert code == 1
    assert keys_file.read_text(encoding="utf-8") == _OLD_KEYS
    assert _leftovers(keys_file.parent) == []
    assert str(keys_file) in err and "PermissionError" in err
    assert "harborrag acl canary-reset --yes" in err
    assert _SECRET_PREFIX not in out + err


def test_refused_reset_exits_with_the_validation_code_and_writes_no_file(
    reset: _Reset, served: _Served, cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A guard refusal prints its reason and tenant, and no advice about revoked keys.

    Mutant killed: every refusal counted as a failure after a write, which tells the
    operator the old keys may be revoked when they all still hold.
    """
    reset.failure = CanaryResetRefusedError(CanaryRefusal.NOT_A_TEST_TENANT, tenant_id="DEFAULT")

    code, _, err = _run(capsys, "--yes", "-o", "json")

    message = _error_message(err)
    assert code == 2
    assert "not_a_test_tenant" in message and "DEFAULT" in message
    assert "revoked" not in message
    assert not _keys_file(cli_project).exists()


def test_canary_reset_refuses_outside_dev_before_opening_the_stack(
    reset: _Reset,
    served: _Served,
    cli_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside dev the command exits 2, naming the reason, before the stores open.

    Not even the keys folder is made. Mutants killed: the guard waits for the reset, after
    the application service has been built and its migrations run against a staging or
    production database; and the keys folder prepared before the guard.
    """
    monkeypatch.setenv("HARBORRAG_ENV", "staging")
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", "postgresql+asyncpg://u:p@127.0.0.1:1/never")
    monkeypatch.setenv("HARBORRAG_SECRETS_ENCRYPTION_KEY", "k" * 44)

    code, _, err = _run(capsys, "--yes", "-o", "json")

    assert code == 2
    assert "not_dev" in _error_message(err)
    assert (reset.calls, served.opened) == ([], 0)
    assert not (cli_project / ".harborrag").exists()


@pytest.mark.parametrize(
    ("exported", "expected"),
    [(None, "/data/sources"), ("", "/data/sources"), ("/srv/sources", "/srv/sources")],
    ids=["unset", "empty", "another-root"],
)
@pytest.mark.usefixtures("reset", "served")
def test_canary_reset_needs_no_worker_source_root(
    exported: str | None,
    expected: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reset uses the path the Compose files mount, unless a root is exported.

    Mutants killed: the variable required again; an exported root ignored.
    """
    if exported is not None:
        monkeypatch.setenv("HARBORRAG_LOCAL_SOURCE_ROOT", exported)
    sink = Mock(wraps=OperationsSourceSink)
    monkeypatch.setattr(acl, "OperationsSourceSink", sink)

    code, _, _ = _run(capsys, "--yes")

    assert code == 0
    assert sink.call_args.kwargs["worker_root"] == PurePosixPath(expected)


@pytest.mark.parametrize("exported", ["  ", " /data/sources"], ids=["spaces", "leading-space"])
def test_canary_reset_refuses_a_source_root_that_is_not_absolute(
    exported: str,
    served: _Served,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spaces count, as in the check of a saved connection, so nothing is opened first."""
    monkeypatch.setenv("HARBORRAG_LOCAL_SOURCE_ROOT", exported)

    code, _, err = _run(capsys, "--yes")

    assert (code, served.opened) == (2, 0)
    assert "HARBORRAG_LOCAL_SOURCE_ROOT" in err


@pytest.mark.parametrize(
    ("folder", "told"),
    [("./missing", "missing is not a folder"), ("", "not set in env/.env.connector")],
    ids=["missing", "blank"],
)
def test_canary_reset_needs_the_mounted_source_folder(
    served: _Served, cli_project: Path, capsys: pytest.CaptureFixture[str], folder: str, told: str
) -> None:
    """Without a folder that ``dev.sh`` mounts, the reset exits 2 and says what to set.

    Mutants killed: the folder not checked, so the reset writes where no worker reads; a
    blank value read as ``docs``, which ``dev.sh`` does not mount.
    """
    (cli_project / "env" / ".env.connector").write_text(
        f"LOCAL_SOURCE_PATH={folder}\n", encoding="utf-8"
    )

    code, _, err = _run(capsys, "--yes")

    assert code == 2
    assert "LOCAL_SOURCE_PATH" in err and told in " ".join(err.split())
    assert served.opened == 0


@pytest.mark.parametrize("problem", ["directory", "world-writable"])
def test_canary_reset_refuses_a_keys_destination_it_cannot_write(
    reset: _Reset,
    served: _Served,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    problem: str,
) -> None:
    """A directory, or a folder others can write to, is refused before the reset runs.

    Mutants killed: a world-writable folder accepted, where another user could swap the
    file; and a directory accepted, so the reset runs and its keys are lost at the rename.
    """
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    target = shared / "keys.json"
    if problem == "directory":
        target.mkdir()
        shared.chmod(0o700)

    code, _, err = _run(capsys, "--yes", "--keys-out", str(target))

    assert code == 2
    assert "--keys-out" in err
    assert (reset.calls, served.opened) == ([], 0)


def test_failed_ingest_writes_no_keys_file_and_says_the_old_one_may_hold_revoked_keys(
    reset: _Reset, served: _Served, cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A reset failing after a write keeps the old keys file and says what that means.

    The error keeps its own status. The engine's note on keys it could not revoke takes
    the place of the claim that every key is revoked. Mutants killed: a failed reset
    writes a partial keys file over the old one, the note dropped, and every key claimed
    revoked beside the note.
    """
    keys_file = _keys_file(cli_project)
    keys_file.parent.mkdir(parents=True)
    keys_file.write_text(_OLD_KEYS, encoding="utf-8")
    failure = HarborUnavailableError(_FAILED_SOURCE)
    failure.add_note("1 keys this canary reset issued could not be revoked")
    reset.failure = failure

    code, _, err = _run(capsys, "--yes", "-o", "json")

    message = _error_message(err)
    assert code == 6
    assert _FAILED_SOURCE in message
    assert f"{keys_file} was left as it was, and its keys may have been revoked" in message
    assert "harborrag acl canary-reset --yes" in message
    assert "1 keys this canary reset issued could not be revoked" in message
    assert "every key it issued is revoked" not in message
    assert keys_file.read_text(encoding="utf-8") == _OLD_KEYS
    assert _leftovers(keys_file.parent) == []


def test_no_acting_admin_says_the_old_keys_may_be_revoked(
    reset: _Reset, served: _Served, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refusal after earlier tenants were reset carries the revoked-keys advice.

    Mutant killed: every refusal counted as made before any write.
    """
    reset.failure = CanaryResetRefusedError(CanaryRefusal.NO_ACTING_ADMIN, tenant_id=TENANT_B)

    code, _, err = _run(capsys, "--yes", "-o", "json")

    message = _error_message(err)
    assert code == 2
    assert "no_acting_admin" in message and "every key it issued is revoked" in message
    assert "its keys may have been revoked" in message


def test_interrupted_reset_writes_no_keys_file(
    reset: _Reset, served: _Served, cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ctrl-C during the reset exits 130 and leaves the old keys file as it was.

    Mutant killed: the reset's failure handler catches ``KeyboardInterrupt`` too, which
    turns Ctrl-C into an error exit.
    """
    keys_file = _keys_file(cli_project)
    keys_file.parent.mkdir(parents=True)
    keys_file.write_text(_OLD_KEYS, encoding="utf-8")
    reset.failure = KeyboardInterrupt()

    code, _, _ = _run(capsys, "--yes", "-o", "json")

    assert code == 130
    assert keys_file.read_text(encoding="utf-8") == _OLD_KEYS
    assert _leftovers(keys_file.parent) == []


def test_close_error_after_a_reset_writes_the_keys_then_says_they_are_live(
    reset: _Reset, served: _Served, cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A store that fails to close after a reset that succeeded loses no key.

    The keys file is written first, and the command then exits 1 with a message that the
    keys in the file are live and closing failed, naming the error's type only. Mutants
    killed: the close error ignored, so the command reports success; the close error
    reported before the keys file is written, which loses live keys.
    """
    reset.unclosed = ("OSError",)

    code, out, err = _run(capsys, "--yes", "-o", "json")

    keys_file = _keys_file(cli_project)
    message = _error_message(err)
    assert code == 1
    assert json.loads(keys_file.read_text(encoding="utf-8"))["snapshot"] == _SNAPSHOT.digest()
    assert stat.S_IMODE(keys_file.stat().st_mode) == 0o600
    assert f"the reset succeeded, and its keys in {keys_file} are live" in message
    assert "closing the access stores afterwards failed (OSError)" in message
    assert "revoked" not in message
    assert _SECRET_PREFIX not in out + err


@pytest.mark.parametrize(
    ("notes", "revoked"),
    [
        pytest.param([], "every key it issued is revoked", id="every-key-revoked"),
        pytest.param(
            ["1 keys this canary reset issued could not be revoked"],
            "1 keys this canary reset issued could not be revoked",
            id="one-key-left",
        ),
        pytest.param(
            ["routing diagnostics: none"], "every key it issued is revoked", id="unrelated-note"
        ),
    ],
)
def test_close_error_of_a_failed_reset_keeps_what_it_says_about_revoked_keys(
    reset: _Reset,
    served: _Served,
    capsys: pytest.CaptureFixture[str],
    notes: list[str],
    revoked: str,
) -> None:
    """A failed reset whose stores also failed to close keeps its own error and advice.

    The close note is added after what the message says about the revoked keys, and is
    never read as a count of keys left. Nor is a note another layer put on the error.
    Mutant killed: every note read as the engine's note on unrevoked keys, so another one
    replaces "every key it issued is revoked".
    """
    failure = HarborUnavailableError(_FAILED_SOURCE)
    for note in [*notes, "closing the access stores also failed (OSError)"]:
        failure.add_note(note)
    reset.failure = failure

    code, _, err = _run(capsys, "--yes", "-o", "json")

    message = _error_message(err)
    assert code == 6
    assert _FAILED_SOURCE in message
    assert (
        f"The reset failed, and {revoked}; closing the access stores also failed (OSError)."
        in message
    )
    assert "its keys may have been revoked" in message


@pytest.mark.usefixtures("umask")
def test_keys_out_is_anchored_where_the_command_was_run(
    reset: _Reset,
    served: _Served,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relative ``--keys-out`` names a file under the folder the user stood in.

    Mutant killed: the destination check creates the missing folder with the umask's
    mode, which other users can list.
    """
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    code, out, err = _run(capsys, "--yes", "--keys-out", "out/keys.json", "-o", "json")

    assert code == 0, err
    assert json.loads(out)["keys_file"] == str(elsewhere / "out" / "keys.json")
    assert stat.S_IMODE((elsewhere / "out").stat().st_mode) == 0o700


@pytest.mark.usefixtures("umask")
def test_write_keys_file_reveals_secrets_only_in_the_file(tmp_path: Path) -> None:
    """The writer reveals ``SecretStr`` values, makes its folder 0700, refuses others.

    Mutant killed: the writer creates the missing folder with the umask's mode.
    """
    path = tmp_path / "nested" / "keys.json"

    acl.write_keys_file(path, {"keys": MappingProxyType({"a": SecretStr("hrk_a")})})

    assert json.loads(path.read_text(encoding="utf-8")) == {"keys": {"a": "hrk_a"}}
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    with pytest.raises(TypeError):
        acl.write_keys_file(path, {"bad": PurePosixPath("/x")})
    assert json.loads(path.read_text(encoding="utf-8")) == {"keys": {"a": "hrk_a"}}


@pytest.mark.parametrize("named", ["staging", "dev"])
def test_canary_reset_reads_the_environment_from_the_checkout_api_env_file(
    reset: _Reset,
    served: _Served,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    named: str,
) -> None:
    """With nothing exported, the checkout's ``env/.env.api`` decides the environment.

    The CLI never exports ``HARBORRAG_ENV``, so a stack's file is the only place that
    names it. Mutant killed: the settings read without the checkout's files, so a
    staging stack's file is ignored and the dev default resets its database.
    """
    cli_project = _checkout(Path.cwd(), f"HARBORRAG_ENV={named}\n")
    monkeypatch.delenv("HARBORRAG_ENV")
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", _POSTGRES_URL)
    monkeypatch.setenv("HARBORRAG_SECRETS_ENCRYPTION_KEY", "k" * 44)

    code, _, err = _run(capsys, "--yes", "-o", "json")

    assert code == (2 if named == "staging" else 0), err
    if named == "staging":
        message = _error_message(err)
        assert "not_dev" in message and "is not set" not in message
        assert (reset.calls, served.opened) == ([], 0)
        assert not _keys_file(cli_project).exists()
    else:
        [(settings, *_)] = reset.calls
        assert settings.env == "dev"


def test_canary_reset_refuses_when_nothing_names_the_environment(
    reset: _Reset,
    served: _Served,
    cli_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``HARBORRAG_ENV`` neither exported nor in a file, the reset is refused.

    The settings fall back to dev, and that default must not pass the guard. Mutant
    killed: the named-environment check removed, so the dev default resets whatever
    database the CLI reads.
    """
    monkeypatch.delenv("HARBORRAG_ENV")

    code, _, err = _run(capsys, "--yes", "-o", "json")

    message = _error_message(err)
    assert code == 2
    assert "not_dev" in message and "HARBORRAG_ENV is not set" in message
    assert (reset.calls, served.opened) == ([], 0)
    assert not _keys_file(cli_project).exists()


def test_canary_reset_refuses_a_checkout_on_the_sqlite_default(
    reset: _Reset,
    served: _Served,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checkout with no control database line exits 1 before the stack opens.

    Its connections would go to the local SQLite default, and its keys to the stack's
    PostgreSQL. Mutant killed: the checkout refusal removed, so the reset splits its
    writes between two stores.
    """
    checkout = _checkout(tmp_path / "checkout")
    monkeypatch.chdir(checkout)
    monkeypatch.delenv("HARBORRAG_PROJECT")
    monkeypatch.delenv("HARBORRAG_CONTROL_DB_URL")

    code, _, err = _run(capsys, "--yes", "-o", "json")

    assert code == 1
    assert err.startswith("Refusing") and "HARBORRAG_CONTROL_DB_URL" in err
    assert (reset.calls, served.opened) == ([], 0)
    assert not _keys_file(checkout).exists()


def test_canary_reset_refuses_a_keys_folder_it_cannot_write(
    reset: _Reset,
    served: _Served,
    cli_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keys folder this user cannot write exits 2 before the reset revokes any key.

    The error names the folder and the reason, not the check's own file. The error panel
    is read with its borders and line breaks flattened, because Rich wraps the reason
    wherever the temporary path's length puts it. Mutant killed: the write check removed,
    so the reset runs and its keys are lost at the write.
    """
    folder = _keys_file(cli_project).parent
    _refusing_mkstemp(monkeypatch, folder)

    code, _, err = _run(capsys, "--yes", "-o", "json")
    message = " ".join(err.replace("│", " ").split())

    assert code == 2
    assert "--keys-out" in message and str(folder) in message
    assert "PermissionError: Permission denied" in message and ".probe-name" not in message
    assert (reset.calls, served.opened) == ([], 0)
    assert not _keys_file(cli_project).exists()


@pytest.mark.parametrize("unwritable", ["source folder", "mounted folder"])
def test_canary_reset_refuses_a_canary_folder_it_cannot_write(
    reset: _Reset,
    served: _Served,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    unwritable: str,
) -> None:
    """A canary folder this user cannot write exits 6 before the stack opens.

    Every folder under the canary folder is checked, and the mounted folder itself
    before the first reset. Mutants killed: the folder check removed, and only the
    canary folder's top checked.
    """
    cli_project = Path.cwd()
    folder = cli_project / "docs"
    if unwritable == "source folder":
        folder = folder / CANARY_FOLDER / TENANT_B / "tenantb"
        folder.mkdir(parents=True)
    deny_creation(monkeypatch, folder)

    code, _, err = _run(capsys, "--yes", "-o", "json")

    message = _error_message(err)
    assert code == 6
    assert str(folder) in message and "PermissionError: Permission denied" in message
    assert ".probe-name" not in message
    assert (reset.calls, served.opened) == ([], 0)
    assert not _keys_file(cli_project).exists()


def test_mid_run_configuration_error_keeps_its_message_and_the_revoked_keys_advice(
    reset: _Reset, served: _Served, cli_project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A configuration error raised during the reset may follow a revocation.

    It prints its own message, as a failed setup does, and the advice to reset again.
    Mutants killed: every configuration error counted as made before any write, and its
    message replaced by the opaque internal error.
    """
    reset.failure = HarborConfigurationError("the access database setting is invalid")

    code, _, err = _run(capsys, "--yes", "-o", "json")

    message = _error_message(err)
    assert code == 1
    assert message.startswith("the access database setting is invalid. The reset failed")
    assert "its keys may have been revoked" in message
    assert not _keys_file(cli_project).exists()


def test_keys_file_records_when_the_reset_started_and_when_its_keys_expire(
    reset: _Reset,
    served: _Served,
    cli_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``issued_at`` is taken before the reset, so no key in the file is older.

    ``expires_at`` is seven days later, the earliest any of its keys expires. Mutant
    killed: the time taken after the reset, which makes the expiry later than the keys'.
    """
    now = [_STARTED]
    monkeypatch.setattr(acl, "utc_now", lambda: now[0])

    async def advancing(
        settings: RuntimeSettings,
        sink: CanarySourceSink,
        *,
        operator: str,
        tenants: Collection[str] | None = None,
    ) -> CanaryResetResult:
        now[0] = _STARTED + timedelta(hours=1)
        return await reset(settings, sink, operator=operator, tenants=tenants)

    monkeypatch.setattr(access_operations, "reset_canary", advancing)

    code, _, err = _run(capsys, "--yes", "-o", "json")

    written = json.loads(_keys_file(cli_project).read_text(encoding="utf-8"))
    assert code == 0, err
    assert written["issued_at"] == "2026-12-01T09:30:00+00:00"
    assert written["expires_at"] == "2026-12-08T09:30:00+00:00"


@pytest.mark.parametrize(
    "store",
    [
        (variable, target)
        for variable in ("HARBORRAG_CONTROL_DB_URL", "HARBORRAG_ACCESS_DB_URL")
        for target in ("other", "never?host=other", "")
    ],
)
def test_mismatched_store_refused_before_opening(
    reset: _Reset,
    served: _Served,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    store: tuple[str, str],
) -> None:
    """Operations, access reads and admin writes must reach the same database.

    Mutant killed: the keys folder prepared before the databases are compared.
    """
    variable, target = store
    monkeypatch.setenv(variable, f"postgresql+asyncpg://u:private@127.0.0.1:1/{target}")
    code, _, err = _run(capsys, "--yes", "-o", "json")
    assert code == 1
    assert variable in err and "private" not in err
    assert (reset.calls, served.opened) == ([], 0)
    assert not Path(".harborrag").exists()


def test_separate_logins_for_one_database_are_accepted(
    reset: _Reset,
    served: _Served,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The management DSN still supplies the login for local operations and ACL writes."""
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", _POSTGRES_URL.replace("u:p", "worker:w"))
    monkeypatch.setenv("HARBORRAG_ACCESS_DB_URL", _POSTGRES_URL.replace("u:p", "reader:r"))
    code, _, err = _run(capsys, "--yes", "-o", "json")
    assert code == 0, err
    assert served.settings is not None and served.settings is reset.calls[0][0]
    assert served.settings.control_db_url.get_secret_value() == _POSTGRES_URL


def test_missing_management_file_blocks_reset(
    reset: _Reset,
    served: _Served,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured stack URL alone does not authorize management operations."""
    monkeypatch.delenv("HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE")
    code, _, err = _run(capsys, "--yes", "-o", "json")
    assert code == 1 and "HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE" in err
    assert (reset.calls, served.opened) == ([], 0)


def test_directory_sync_failure_reports_live_replacement(
    reset: _Reset,
    served: _Served,
    cli_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rename already made the new keys visible when syncing their directory fails."""
    path = _keys_file(cli_project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_OLD_KEYS, encoding="utf-8")
    sync = os.fsync

    def fail_directory(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "sync failed")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    code, out, err = _run(capsys, "--yes", "-o", "json")
    assert code == 1 and len(reset.calls) == 1
    assert json.loads(path.read_text())["snapshot"] == _SNAPSHOT.digest()
    assert "live" in err and "durability" in err and str(path) in err
    assert _SECRET_PREFIX not in err + out
    assert _leftovers(path.parent) == []


@pytest.mark.parametrize("component", ["root", "tenant", "source", "file"])
def test_preflight_rejects_linked_canary_paths(
    reset: _Reset,
    served: _Served,
    cli_project: Path,
    capsys: pytest.CaptureFixture[str],
    component: str,
) -> None:
    """A link below the mount must stop the reset before even opening the stores."""
    outside = cli_project / "outside"
    outside.mkdir()
    target = outside / "private"
    target.write_text("original", encoding="utf-8")
    root = cli_project / "docs" / CANARY_FOLDER
    source = root / TENANT_A / "employees"
    link = {
        "root": root,
        "tenant": root / TENANT_A,
        "source": source,
        "file": source / "canary.md",
    }[component]
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target if component == "file" else outside)
    code, _, err = _run(capsys, "--yes", "-o", "json")
    assert code == 6 and "cannot write" in err
    assert (reset.calls, served.opened) == ([], 0)
    assert target.read_text() == "original"


@pytest.mark.parametrize("component", ["tenant", "source", "document"])
def test_preflight_rejects_wrong_entry_type_before_revocation(
    reset: _Reset,
    served: _Served,
    cli_project: Path,
    capsys: pytest.CaptureFixture[str],
    component: str,
) -> None:
    """A file in place of a folder or a directory at a document path blocks the reset."""
    tenant = cli_project / "docs" / CANARY_FOLDER / TENANT_B
    source = tenant / "tenantb"
    if component == "document":
        (source / "canary.md").mkdir(parents=True)
    else:
        path = tenant if component == "tenant" else source
        path.parent.mkdir(parents=True)
        path.touch()

    code, _, err = _run(capsys, "--yes", "-o", "json")

    assert code == 6 and "cannot write" in err
    assert "canary.md" not in err
    assert (reset.calls, served.opened) == ([], 0)
