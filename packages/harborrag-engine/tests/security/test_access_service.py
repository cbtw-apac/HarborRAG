from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from harborrag_core.contracts.errors import HarborAuthError, HarborAuthorizationUnavailableError
from harborrag_core.ports.access import LoadedKey
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.grants import CallerAccess
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.testing.acl_canary import CANARY_CORPUS, CANARY_ISSUED_AT, canary_source_id
from harborrag_engine.security import AccessService, AccessServiceOptions

pytestmark = [pytest.mark.unit, pytest.mark.acl]

INVALID_KEY_MESSAGE = "invalid API key"


class FakeClock:
    """A wall clock and a monotonic counter that advance together."""

    def __init__(self) -> None:
        self.now: datetime = CANARY_ISSUED_AT
        self.ticks: float = 0.0

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.ticks += seconds

    def wall(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.ticks


def _service(
    store: InMemoryAccessStore, clock: FakeClock, *, cache_size: int = 10_000
) -> AccessService:
    return AccessService(
        store,
        AccessServiceOptions(environment="dev", cache_size=cache_size),
        clock=clock.wall,
        monotonic=clock.monotonic,
    )


def _granted_source_ids(access: CallerAccess) -> set[str]:
    return {str(grant.target.source_id) for grant in access.grants}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def corpus_store() -> tuple[InMemoryAccessStore, dict[str, str]]:
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    return store, dict(raw_keys)


@pytest.mark.asyncio
async def test_context_for_key_hr_user_has_hr_and_recruitment(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store

    access = await _service(store, clock).context_for_key(raw_keys["hr.user"])

    assert access.group_ids == {store.group_id("HR"), store.group_id("Recruitment")}
    assert access.key_id == store.key_id("hr.user")
    assert str(canary_source_id("cpm")) in _granted_source_ids(access)


@pytest.mark.asyncio
async def test_context_for_key_service_key_acts_as_its_group(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store

    access = await _service(store, clock).context_for_key(raw_keys["workflow.service"])

    assert access.caller.principal_id.startswith("group:")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["malformed", "unknown", "wrong_secret", "revoked", "expired", "other_environment"]
)
async def test_context_for_key_rejections_are_identical_401(
    case: str,
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]],
    clock: FakeClock,
) -> None:
    store, raw_keys = corpus_store
    raw = raw_keys["hr.user"]
    if case == "malformed":
        raw = "not-a-key"
    elif case == "unknown":
        raw = generate_key("dev").raw_key
    elif case == "wrong_secret":
        raw = raw[:-1] + ("A" if raw[-1] != "A" else "B")
    elif case == "revoked":
        store.revoke_key("hr.user", CANARY_ISSUED_AT)
    elif case == "expired":
        store.set_key_expiry("hr.user", CANARY_ISSUED_AT - timedelta(seconds=1))
    else:
        store, other_keys = InMemoryAccessStore.from_corpus(
            CANARY_CORPUS, environment="prod", issued_at=CANARY_ISSUED_AT
        )
        raw = other_keys["hr.user"]

    with pytest.raises(HarborAuthError) as raised:
        await _service(store, clock).context_for_key(raw)

    assert str(raised.value) == INVALID_KEY_MESSAGE
    assert raised.value.forbidden is False


@pytest.mark.asyncio
async def test_wrong_secret_rejected_while_context_cached(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store
    service = _service(store, clock)
    raw = raw_keys["hr.user"]
    await service.context_for_key(raw)

    with pytest.raises(HarborAuthError) as raised:
        await service.context_for_key(raw[:-1] + ("A" if raw[-1] != "A" else "B"))

    assert str(raised.value) == INVALID_KEY_MESSAGE
    assert raised.value.forbidden is False
    assert store.calls["load_key"] == 2


@pytest.mark.asyncio
async def test_unknown_key_is_looked_up_once_within_five_seconds(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, _ = corpus_store
    service = _service(store, clock)
    raw = generate_key("dev").raw_key

    for _ in range(2):
        with pytest.raises(HarborAuthError):
            await service.context_for_key(raw)
    clock.advance(6)
    with pytest.raises(HarborAuthError):
        await service.context_for_key(raw)

    assert store.calls["load_key"] == 2


@pytest.mark.asyncio
async def test_context_is_cached_one_store_lookup(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store
    service = _service(store, clock)

    await service.context_for_key(raw_keys["hr.user"])
    await service.context_for_key(raw_keys["hr.user"])

    assert store.calls["load_key"] == 1


@pytest.mark.asyncio
async def test_revoked_grant_invisible_after_ttl(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store
    service = _service(store, clock)
    cpm = str(canary_source_id("cpm"))
    await service.context_for_key(raw_keys["hr.user"])
    store.revoke_grant("HR", "cpm")

    clock.advance(59)
    assert cpm in _granted_source_ids(await service.context_for_key(raw_keys["hr.user"]))

    clock.advance(2)
    assert cpm not in _granted_source_ids(await service.context_for_key(raw_keys["hr.user"]))


@pytest.mark.asyncio
async def test_context_reloaded_and_rejected_after_cached_key_expires(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store
    store.set_key_expiry("hr.user", CANARY_ISSUED_AT + timedelta(seconds=30))
    service = _service(store, clock)
    await service.context_for_key(raw_keys["hr.user"])

    clock.advance(31)

    with pytest.raises(HarborAuthError) as raised:
        await service.context_for_key(raw_keys["hr.user"])
    assert str(raised.value) == INVALID_KEY_MESSAGE


@pytest.mark.asyncio
async def test_default_store_and_service_resolve_hr_user_under_the_real_clock() -> None:
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS)
    service = AccessService(store, AccessServiceOptions(environment="dev"))

    access = await service.context_for_key(raw_keys["hr.user"])

    assert access.key_id == store.key_id("hr.user")


@pytest.mark.asyncio
async def test_context_for_key_rejects_key_whose_owner_was_deleted(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store
    store.delete_owner("workflow.service")

    with pytest.raises(HarborAuthError) as raised:
        await _service(store, clock).context_for_key(raw_keys["workflow.service"])

    assert str(raised.value) == INVALID_KEY_MESSAGE


@pytest.mark.asyncio
async def test_cached_context_rejected_when_wall_clock_passes_expiry_inside_ttl(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store
    store.set_key_expiry("hr.user", CANARY_ISSUED_AT + timedelta(seconds=30))
    service = _service(store, clock)
    await service.context_for_key(raw_keys["hr.user"])

    clock.now += timedelta(seconds=31)

    with pytest.raises(HarborAuthError):
        await service.context_for_key(raw_keys["hr.user"])


def test_cache_ttl_above_60_seconds_rejected() -> None:
    with pytest.raises(ValueError, match="cache_ttl"):
        AccessServiceOptions(environment="dev", cache_ttl=timedelta(seconds=61))


def test_access_service_options_reject_unknown_environment() -> None:
    """Kills the mutant that drops the environment validation."""
    with pytest.raises(ValueError, match="environment"):
        AccessServiceOptions(environment="production")


@pytest.mark.asyncio
async def test_store_unavailable_raises_and_is_not_cached(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store
    service = _service(store, clock)
    store.fail = True

    with pytest.raises(HarborAuthorizationUnavailableError):
        await service.context_for_key(raw_keys["hr.user"])

    store.fail = False
    access = await service.context_for_key(raw_keys["hr.user"])
    assert access.key_id == store.key_id("hr.user")


@pytest.mark.asyncio
async def test_cache_evicts_least_recently_used_key_when_full(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store
    service = _service(store, clock, cache_size=1)

    await service.context_for_key(raw_keys["hr.user"])
    await service.context_for_key(raw_keys["eng.user"])
    await service.context_for_key(raw_keys["hr.user"])

    assert store.calls["load_key"] == 3


@pytest.mark.asyncio
async def test_forget_key_drops_cached_context(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    store, raw_keys = corpus_store
    service = _service(store, clock)
    await service.context_for_key(raw_keys["hr.user"])

    service.forget_key(store.key_id("hr.user"))
    await service.context_for_key(raw_keys["hr.user"])

    assert store.calls["load_key"] == 2


class _StoreThatHoldsLoads(InMemoryAccessStore):
    """Holds each ``load_key`` after it has read the store, until ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.read_done = asyncio.Event()
        self.release = asyncio.Event()

    async def load_key(self, key_id: ApiKeyId) -> LoadedKey | None:
        loaded = await super().load_key(key_id)
        self.read_done.set()
        await self.release.wait()
        return loaded


@pytest.mark.asyncio
async def test_forget_key_during_a_load_keeps_the_old_context_out_of_the_cache(
    clock: FakeClock,
) -> None:
    store, raw_keys = _StoreThatHoldsLoads.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    service = _service(store, clock)
    in_flight = asyncio.create_task(service.context_for_key(raw_keys["hr.user"]))
    await store.read_done.wait()

    store.revoke_key("hr.user", clock.now)
    service.forget_key(store.key_id("hr.user"))
    store.release.set()
    await in_flight

    with pytest.raises(HarborAuthError, match=INVALID_KEY_MESSAGE):
        await service.context_for_key(raw_keys["hr.user"])
    assert store.calls["load_key"] == 2
