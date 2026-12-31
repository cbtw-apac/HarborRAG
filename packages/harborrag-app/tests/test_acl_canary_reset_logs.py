"""What ``harborrag acl canary-reset`` logs when it fails, over the runtime's own reset.

The CLI holds its log lines back until a command succeeds. These tests check that the
reset's failures print them, since they name what else went wrong, and that no raw key and
no URL with a password comes with them.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import NoReturn

import pytest
from canary_stack import InMemoryAccess, Stack, hermetic_cli, in_memory_access

from harborrag_app.cli import acl_canary_sink, invoke
from harborrag_app.cli import main as cli
from harborrag_app.cli.commands import acl
from harborrag_core.contracts.errors import CanaryRefusal, CanaryResetRefusedError
from harborrag_core.ports.canary import CanarySourceSink
from harborrag_core.security.access_admin import KeyRevocation
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import CanaryResetTools
from harborrag_engine.security.canary_reset import FAILED_RUN_REVOCATION_REASON
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.security import access_operations

pytestmark = [pytest.mark.unit, pytest.mark.acl]

_KEY = "hrk_dev_synthetic-key-text"
_PASSWORD = "synthetic-password"
_SECRET_TEXT = f"{_KEY} was refused by postgresql://harborrag:{_PASSWORD}@db/harborrag"
"""Error text no line may repeat, holding a raw key and a URL with a password."""


@pytest.fixture
def access() -> InMemoryAccess:
    """The access and admin services the reset opens, over one in-memory store."""
    return in_memory_access()


@pytest.fixture
def stack(
    access: InMemoryAccess, cli_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Stack:
    """The command over the runtime's reset, whose access store fails to close.

    The close error's text holds secrets. It is also logged with its traceback, as the
    runtime logs an unexpected failure.
    """
    hermetic_cli(cli_project, tmp_path / "home", monkeypatch)
    stack = Stack(cli_project / "docs", access.store)

    async def fail_to_close() -> NoReturn:
        error = RuntimeError(_SECRET_TEXT)
        logging.getLogger("harborrag.runtime.canary_test").warning(
            "canary_test.close_failed", exc_info=error
        )
        raise error

    async def open_tools(
        settings: RuntimeSettings,
        sink: CanarySourceSink,
        closers: list[Callable[[], Awaitable[None]]],
    ) -> CanaryResetTools:
        closers.append(fail_to_close)
        return CanaryResetTools(admin=access.admin, access=access.access, sink=sink)

    @asynccontextmanager
    async def local_operations(*, settings: RuntimeSettings) -> AsyncIterator[Stack]:
        yield stack

    monkeypatch.setattr(access_operations, "_open_tools", open_tools)
    monkeypatch.setattr(invoke, "local_operations", local_operations)
    monkeypatch.setattr(acl_canary_sink, "_POLL_INTERVAL_SECONDS", 0.0)
    return stack


def _run(capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    """Run the reset, and return its exit code and everything it printed."""
    capsys.readouterr()
    code = cli.main(["acl", "canary-reset", "--yes", "-o", "json"])
    printed = capsys.readouterr()
    return code, printed.out + printed.err


def _refuse(monkeypatch: pytest.MonkeyPatch, stack: Stack) -> None:
    async def refuse(*args: object, **kwargs: object) -> NoReturn:
        raise CanaryResetRefusedError(CanaryRefusal.FOREIGN_SOURCE, source_key="rogue")

    monkeypatch.setattr(access_operations, "reset_canary_corpus", refuse)


def _fail_the_ingestion(monkeypatch: pytest.MonkeyPatch, stack: Stack) -> None:
    stack.host_root = stack.host_root / "unmounted"


def _fail_the_keys_file(monkeypatch: pytest.MonkeyPatch, stack: Stack) -> None:
    def refuse(*args: object, **kwargs: object) -> NoReturn:
        raise OSError(_SECRET_TEXT)

    monkeypatch.setattr(acl, "write_keys_file", refuse)


def _write_the_keys_file(monkeypatch: pytest.MonkeyPatch, stack: Stack) -> None:
    """Leave the close error as the only failure."""


@pytest.mark.parametrize(
    ("fail", "reported"),
    [
        pytest.param(_refuse, "foreign_source", id="refused-by-the-guard"),
        pytest.param(_fail_the_ingestion, "The reset failed", id="reset-failed"),
        pytest.param(_fail_the_keys_file, "could not be written", id="keys-file-not-written"),
        pytest.param(_write_the_keys_file, "need not run again", id="only-the-close-failed"),
    ],
)
def test_failed_reset_prints_the_warnings_it_held_and_no_secret(
    stack: Stack,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    fail: Callable[[pytest.MonkeyPatch, Stack], None],
    reported: str,
) -> None:
    """Each failure prints the store that did not close, then its own error.

    The keys file's failure and the guard's refusal say nothing else about that store.
    Mutants killed: the held lines dropped with any of these failures; and a line printed
    with its traceback, whose error text holds a key and a password.
    """
    fail(monkeypatch, stack)

    code, printed = _run(capsys)

    assert code != 0
    assert reported in printed
    assert "access_operations.store_not_closed" in printed
    assert "canary_test.close_failed" in printed
    assert printed.index("store_not_closed") < printed.index(reported)
    assert _KEY not in printed and _PASSWORD not in printed
    assert "hrk_" not in printed


def test_failed_reset_names_a_key_it_could_not_revoke_by_its_id(
    access: InMemoryAccess,
    stack: Stack,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine's warning on a key left live reaches the operator, without its error text.

    The message only counts the keys. Mutant killed: the warning that says which key and
    why dropped with the failure.
    """
    left: list[str] = []
    apply = InMemoryAccessStore.apply

    async def refuse_one(store: InMemoryAccessStore, change: object, **fields: object) -> bool:
        if isinstance(change, KeyRevocation) and change.reason == FAILED_RUN_REVOCATION_REASON:
            if not left:
                left.append(str(change.key_id))
                raise RuntimeError(_SECRET_TEXT)
        return await apply(store, change, **fields)  # type: ignore[arg-type]  # passed on as given

    monkeypatch.setattr(InMemoryAccessStore, "apply", refuse_one)
    _fail_the_ingestion(monkeypatch, stack)

    _, printed = _run(capsys)

    assert "1 keys this canary reset issued could not be revoked" in printed
    assert f"key_id={left[0]}" in printed and "error_type=RuntimeError" in printed
    assert _KEY not in printed and _PASSWORD not in printed
    assert "hrk_" not in printed
