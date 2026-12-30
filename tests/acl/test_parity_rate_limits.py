"""The parity suite stays under the API's rate limits, on a stack and in process.

No stack is contacted: the transport answers in memory and time moves only when the pacer
sleeps. Every key is synthetic.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from e2e_stack import Pacer, key_users, read_keys_file

from harborrag_app.api.settings import ApiSettings
from harborrag_core.security.canary_corpus import TENANT_A, TENANT_B

from .parity_support import KEY_NAMES, ME_PATH, SEARCH_PATH, HttpRequest, bearer
from .parity_worlds import StackSurfaces, read_stack_config

pytestmark = [pytest.mark.unit, pytest.mark.acl]

API_URL = "http://stack.invalid"
MCP_URL = "http://stack.invalid/mcp"
SEARCH = HttpRequest("POST", SEARCH_PATH, {"query": "CANARY"})
SEARCH_SPACING = 1.2
"""Seconds between two searches of one user: 50 a minute, under the API's 60."""
IN_PROCESS_LIMIT = 10_000


class _Clock:
    """A clock that moves only when the pacer sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Answers(httpx.AsyncBaseTransport):
    """A stack that answers every request with an empty 200."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request)


@pytest.fixture
def keys_file(tmp_path: Path) -> Path:
    """Return a keys file of synthetic keys that expires tomorrow."""
    path = tmp_path / "keys.json"
    payload = {
        "version": 1,
        "environment": "dev",
        "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "keys": {name: f"synthetic-{name}" for name in KEY_NAMES},
        "admin_keys": {TENANT_A: "synthetic-admin-a", TENANT_B: "synthetic-admin-b"},
        "project_ids": {},
        "source_ids": {},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_every_world_of_a_run_shares_one_pacer(keys_file: Path) -> None:
    """Kills the mutant where each test's world paces from zero.

    A test that polls hr.user's search would then add to the searches hr.user sent in the
    test before it, and the stack would answer 429.
    """
    first, second = (read_stack_config(API_URL, MCP_URL, keys_file) for _ in range(2))

    assert first.pacer is second.pacer


@pytest.mark.asyncio
async def test_searches_of_one_user_stay_spaced_from_one_world_to_the_next(
    keys_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The acting admin and acl.admin are one user, whose searches go 1.2 s apart.

    Another user's search and a request that takes no per-minute capacity go at once.

    Kills: a fixed pause per request, which lets one user pass 60 searches a minute; a
    pause for every request, which slows requests the limit does not count.
    """
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _Answers)
    clock = _Clock()
    pacer = Pacer(users=key_users(read_keys_file(keys_file)), clock=clock, sleep=clock.sleep)
    config = replace(read_stack_config(API_URL, MCP_URL, keys_file), pacer=pacer)
    sent: list[float] = []

    for surfaces, other_user in (
        (StackSurfaces(config), "hr.user"),
        (StackSurfaces(config), "eng.user"),
    ):
        async with surfaces.serve() as served:
            for raw_key in (surfaces.admin_key, surfaces.keys["acl.admin"]):
                await served.http(bearer(raw_key), SEARCH)
                sent.append(clock.now)
            await served.http(bearer(surfaces.admin_key), HttpRequest("GET", ME_PATH))
            await served.http(bearer(surfaces.keys[other_user]), SEARCH)
            assert clock.now == sent[-1]

    assert sent == pytest.approx([SEARCH_SPACING * step for step in range(4)])


def test_in_process_app_has_no_rate_limit_a_test_reaches() -> None:
    """Kills the mutant that raises the per-second rates and leaves 60 searches a minute."""
    settings = ApiSettings()
    limits = settings.default_capacity_limits()

    assert min(settings.http_rate_default, settings.http_rate_chat) >= IN_PROCESS_LIMIT
    assert {
        tier.requests_per_minute for tier in (limits.user, limits.principal, limits.tenant)
    } == {IN_PROCESS_LIMIT}
