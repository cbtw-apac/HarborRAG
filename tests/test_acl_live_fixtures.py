"""The root conftest's guard for the disposable services the live ACL tests run on."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.acl]

ROOT = Path(__file__).resolve().parents[1]
POSTGRES_URL = "HARBORRAG_ACL_TEST_POSTGRES_URL"
SET_URL = "postgresql+asyncpg://acl:secret@127.0.0.1:5432/acl"


def _root_conftest() -> ModuleType:
    spec = importlib.util.spec_from_file_location("harborrag_root_conftest", ROOT / "conftest.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("value", ["", None], ids=["empty", "unset"])
def test_require_live_url_fails_in_ci_when_unset(value: str | None) -> None:
    """Under CI a missing service URL fails the test and names the variable.

    A skip is caught too, so the mutant fails this test instead of skipping it.

    Mutant killed: a skip in CI, which turns a missing service into a silent pass.
    """
    environ = {"CI": "true"} if value is None else {"CI": "true", POSTGRES_URL: value}

    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception)) as refused:
        _root_conftest().require_live_url(POSTGRES_URL, environ=environ)

    assert refused.type is pytest.fail.Exception
    assert POSTGRES_URL in str(refused.value)


def test_require_live_url_skips_locally_when_unset() -> None:
    """Outside CI a missing service URL skips the test, so a laptop without one stays green."""
    with pytest.raises(pytest.skip.Exception, match=POSTGRES_URL):
        _root_conftest().require_live_url(POSTGRES_URL, environ={})


def test_require_live_url_returns_the_set_value() -> None:
    """A set service URL is returned as it is, under CI or not."""
    conftest = _root_conftest()

    assert conftest.require_live_url(POSTGRES_URL, environ={POSTGRES_URL: SET_URL}) == SET_URL
    assert (
        conftest.require_live_url(POSTGRES_URL, environ={"CI": "true", POSTGRES_URL: SET_URL})
        == SET_URL
    )


def test_run_on_own_loop_finishes_a_coroutine_from_inside_a_running_loop() -> None:
    """A coroutine runs to its end whether or not the caller's thread runs a loop.

    A module-scoped async fixture can be the first to request the PostgreSQL template,
    and the template is built from inside that fixture's running loop.

    Mutant killed: the coroutine run with ``asyncio.run`` on the caller's thread, which
    raises ``RuntimeError`` inside a running loop, so every live case of such a module
    errors when it runs alone.
    """
    conftest = _root_conftest()

    async def answer() -> int:
        await asyncio.sleep(0)
        return 42

    async def from_a_running_loop() -> int:
        return int(conftest.run_on_own_loop(answer()))

    assert asyncio.run(from_a_running_loop()) == 42
    assert conftest.run_on_own_loop(answer()) == 42
