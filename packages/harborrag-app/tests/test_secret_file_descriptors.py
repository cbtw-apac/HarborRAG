"""The CLI's secret file writers close their descriptor and remove their file on a failure."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

import pytest
from pydantic import SecretStr

from harborrag_app.cli.commands.acl import write_keys_file
from harborrag_app.cli.commands.auth_keys import write_secret_file

pytestmark = [pytest.mark.unit, pytest.mark.acl]


def _write_canary_keys(path: Path, secret: str) -> None:
    write_keys_file(path, {"keys": SecretStr(secret)})


@pytest.mark.parametrize("write", [write_secret_file, _write_canary_keys])
def test_a_secret_file_that_cannot_be_opened_as_text_is_closed_and_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: Callable[[Path, str], None]
) -> None:
    """The writer owns the descriptor until ``os.fdopen`` succeeds, so it closes it itself.

    The error is the caller's own, and no file is left behind. Mutant killed: the
    descriptor closed only by the file object, which a failing ``os.fdopen`` never makes.
    """
    opened: list[int] = []

    def refuse(descriptor: int, *args: object, **kwargs: object) -> NoReturn:
        opened.append(descriptor)
        raise OSError("cannot wrap the descriptor")

    monkeypatch.setattr(os, "fdopen", refuse)

    with pytest.raises(OSError, match="cannot wrap the descriptor"):
        write(tmp_path / "secret", "hrk_x")

    [descriptor] = opened
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(descriptor)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("write", [write_secret_file, _write_canary_keys])
def test_a_secret_file_is_closed_once_and_before_it_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: Callable[[Path, str], None]
) -> None:
    """A failed sync closes the descriptor once, then removes the file.

    Windows cannot remove an open file. Mutants killed: the descriptor closed only after
    the cleanup, which leaves the secret there; and closed by the file object as well,
    which could close another thread's file.
    """
    events: list[str] = []
    close, unlink = os.close, Path.unlink

    def record_close(descriptor: int) -> None:
        events.append("close")
        close(descriptor)

    def record_unlink(path: Path, *, missing_ok: bool = False) -> None:
        events.append("unlink")
        unlink(path, missing_ok=missing_ok)

    def refuse(descriptor: int) -> NoReturn:
        raise OSError("cannot sync")

    monkeypatch.setattr(os, "close", record_close)
    monkeypatch.setattr(Path, "unlink", record_unlink)
    monkeypatch.setattr(os, "fsync", refuse)

    with pytest.raises(OSError, match="cannot sync"):
        write(tmp_path / "secret", "hrk_x")

    assert events == ["close", "unlink"]
    assert list(tmp_path.iterdir()) == []
