"""The canary reset's revocation of every key a failed run issued, when a step of it fails."""

from __future__ import annotations

import logging
from datetime import datetime

import pytest

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_core.security.access_admin import AccessChange, AuditActor, KeyRevocation
from harborrag_core.security.grants import CallerAccess
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security.canary_reset import FAILED_RUN_REVOCATION_REASON

from .test_canary_reset import TENANT_A_ID, _live_key_ids, _reset_world

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CANARY_RESET_LOGGER = "harborrag.engine.security.canary_reset"
KEY_NOT_REVOKED_EVENT = "canary_reset.key_not_revoked"
REVOKE_ERROR_TEXT = "store said no for synthetic-key-text"
"""Message of the revocation error, which no log record may repeat."""
UNREVOKED_ONE = "1 keys this canary reset issued could not be revoked; the next reset revokes them"


class _FirstRunRevocationBreaks(InMemoryAccessStore):
    """A store whose first revocation of a failed run's key raises ``RuntimeError``.

    Attributes:
        broken: ID of the key whose revocation raised, once one has.
    """

    broken: ApiKeyId | None = None

    async def apply(self, change: AccessChange, *, actor: AuditActor, at: datetime) -> bool:
        """Raise on the first revocation a failed run asks for, else apply the change."""
        if isinstance(change, KeyRevocation) and change.reason == FAILED_RUN_REVOCATION_REASON:
            if self.broken is None:
                self.broken = change.key_id
                raise RuntimeError(REVOKE_ERROR_TEXT)
        return await super().apply(change, actor=actor, at=at)


@pytest.mark.asyncio
async def test_a_revocation_failing_with_any_error_still_revokes_the_other_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A revocation that raises a plain error leaves only that key live.

    The run's later keys and its acting admin key are still revoked, and the run's own
    error is raised with the note that one key is left. The log names the key and the
    error's type, never its message. Mutants killed: only ``HarborError`` caught, so the
    plain error stops the loop and replaces the run's error; the loop stopped at the first
    failure; the revocation's error raised instead of the run's own; the error's message
    logged.
    """
    caplog.set_level(logging.WARNING, logger=CANARY_RESET_LOGGER)
    store = _FirstRunRevocationBreaks()
    world = _reset_world(store)
    await world.reset()
    world.sink.fail_ingest = "tech"

    with pytest.raises(HarborUnavailableError, match="tech") as failed:
        await world.reset()

    assert await _live_key_ids(world, TENANT_A_ID) == {store.broken}
    assert failed.value.__notes__ == [UNREVOKED_ONE]
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "event", None) == KEY_NOT_REVOKED_EVENT and r.levelno == logging.WARNING
    ]
    assert (record.key_id, record.error_type) == (store.broken, "RuntimeError")
    assert REVOKE_ERROR_TEXT not in caplog.text


@pytest.mark.parametrize(
    ("failing_lookups", "live", "notes"),
    [
        pytest.param(1, 0, [], id="lookup-fails-once"),
        pytest.param(None, 1, [UNREVOKED_ONE], id="lookup-keeps-failing"),
    ],
)
@pytest.mark.asyncio
async def test_acting_key_whose_lookup_fails_is_revoked_or_counted(
    monkeypatch: pytest.MonkeyPatch, failing_lookups: int | None, live: int, notes: list[str]
) -> None:
    """The acting admin's key is tracked from the moment it is issued.

    Its lookup fails right after the bootstrap issued it, and the run's error is raised.
    The key is revoked once a later lookup works, or counted in the note when none does,
    so what the message says about revoked keys stays true. Mutants killed: the acting key
    tracked only once it resolves, which leaves it live and unmentioned; the acting admin
    looked up outside the revocation's catch, so a failing lookup replaces the run's error.
    """
    world = _reset_world()
    access = world.world.access
    lookup = access.context_for_key
    raised: list[HarborUnavailableError] = []

    async def failing_lookup(raw_key: str) -> CallerAccess:
        if failing_lookups is None or len(raised) < failing_lookups:
            raised.append(HarborUnavailableError("permission store unavailable"))
            raise raised[-1]
        return await lookup(raw_key)

    monkeypatch.setattr(access, "context_for_key", failing_lookup)

    with pytest.raises(HarborUnavailableError) as failed:
        await world.reset()

    assert failed.value is raised[0]
    assert getattr(failed.value, "__notes__", []) == notes
    assert len(await _live_key_ids(world, TENANT_A_ID)) == live
