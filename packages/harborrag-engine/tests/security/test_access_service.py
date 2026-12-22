"""Access service key checks and scope resolution on the canary corpus."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    KeyChecksBusyError,
)
from harborrag_core.ports.access import LoadedKey
from harborrag_core.schemas.ids import ApiKeyId, TenantId
from harborrag_core.security.access_admin import AuditActor, KeyIssue
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import CANARY_CORPUS, CANARY_ISSUED_AT, canary_source_id
from harborrag_core.security.grants import Caller, CallerAccess, CallerKind
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import AccessService, AccessServiceOptions, access_service

from .fake_clock import FakeClock

pytestmark = [pytest.mark.unit, pytest.mark.acl]

INVALID_KEY_MESSAGE = "invalid API key"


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
    """A fake clock the test advances by hand."""
    return FakeClock()


@pytest.fixture
def corpus_store() -> tuple[InMemoryAccessStore, dict[str, str]]:
    """An in-memory access store from the canary corpus, with each corpus key's raw key."""
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    return store, dict(raw_keys)


@pytest.mark.asyncio
async def test_context_for_key_hr_user_has_hr_and_recruitment(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """An HR and Recruitment user's key resolves to both groups, the key ID and the EMPLOYEES grant."""
    store, raw_keys = corpus_store

    access = await _service(store, clock).context_for_key(raw_keys["hr.user"])

    assert access.group_ids == {store.group_id("HR"), store.group_id("Recruitment")}
    assert access.key_id == store.key_id("hr.user")
    assert str(canary_source_id("employees")) in _granted_source_ids(access)


@pytest.mark.asyncio
async def test_context_for_key_service_key_acts_as_its_group(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """A service key resolves to a context whose principal is its group, not a user."""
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
    """Malformed, unknown, wrong-secret, revoked, expired and foreign keys all get one 401."""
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
    """A wrong secret is rejected even while the right key is cached, and the store is asked."""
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
    """An unknown key is looked up once per five-second window."""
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
    """Two calls with the same key look the key up in the store once."""
    store, raw_keys = corpus_store
    service = _service(store, clock)

    await service.context_for_key(raw_keys["hr.user"])
    await service.context_for_key(raw_keys["hr.user"])

    assert store.calls["load_key"] == 1


@pytest.mark.asyncio
async def test_revoked_grant_invisible_after_ttl(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """A revoked grant is still seen inside the 60 second cache window and gone just after it."""
    store, raw_keys = corpus_store
    service = _service(store, clock)
    employees = str(canary_source_id("employees"))
    await service.context_for_key(raw_keys["hr.user"])
    store.revoke_grant("HR", "employees")

    clock.advance(59)
    assert employees in _granted_source_ids(await service.context_for_key(raw_keys["hr.user"]))

    clock.advance(2)
    assert employees not in _granted_source_ids(await service.context_for_key(raw_keys["hr.user"]))


@pytest.mark.asyncio
async def test_context_reloaded_and_rejected_after_cached_key_expires(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """A cached key that expires is reloaded after the cache window and then rejected."""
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
    """The default in-memory store and service resolve the HR user's key using the real clock."""
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS)
    service = AccessService(store, AccessServiceOptions(environment="dev"))

    access = await service.context_for_key(raw_keys["hr.user"])

    assert access.key_id == store.key_id("hr.user")


@pytest.mark.asyncio
async def test_context_for_key_rejects_key_whose_owner_was_deleted(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """A key whose owner has been deleted is rejected with the same unauthorized error."""
    store, raw_keys = corpus_store
    store.delete_owner("workflow.service")

    with pytest.raises(HarborAuthError) as raised:
        await _service(store, clock).context_for_key(raw_keys["workflow.service"])

    assert str(raised.value) == INVALID_KEY_MESSAGE


@pytest.mark.asyncio
async def test_cached_context_rejected_when_wall_clock_passes_expiry_inside_ttl(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """A cached context is rejected once the clock passes the key's expiry."""
    store, raw_keys = corpus_store
    store.set_key_expiry("hr.user", CANARY_ISSUED_AT + timedelta(seconds=30))
    service = _service(store, clock)
    await service.context_for_key(raw_keys["hr.user"])

    clock.now += timedelta(seconds=31)

    with pytest.raises(HarborAuthError):
        await service.context_for_key(raw_keys["hr.user"])


def test_cache_ttl_above_60_seconds_rejected() -> None:
    """A cache time-to-live above 60 seconds is refused when the options are built."""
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
    """A store outage raises the unavailable error, is not cached, and recovers on the next call."""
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
    """With room for one entry, a second key evicts the first, so the first is looked up again."""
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
    """Forgetting a key drops its cached context, so the next call looks it up again."""
    store, raw_keys = corpus_store
    service = _service(store, clock)
    await service.context_for_key(raw_keys["hr.user"])

    service.forget_key(store.key_id("hr.user"))
    await service.context_for_key(raw_keys["hr.user"])

    assert store.calls["load_key"] == 2


@pytest.mark.asyncio
async def test_context_for_key_carries_a_moved_keys_legacy_owner(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """A key moved by migration 0055 keeps its old owner; every other key has none.

    Mutant killed: ``legacy_owner`` dropped between the loaded key and the caller's access,
    which makes a moved key act as its group and orphans its conversations.
    """
    store, raw_keys = corpus_store
    store.set_legacy_owner("workflow.service", "user-alex")
    service = _service(store, clock)

    moved = await service.context_for_key(raw_keys["workflow.service"])
    other = await service.context_for_key(raw_keys["hr.user"])

    assert (moved.legacy_owner, other.legacy_owner) == ("user-alex", None)
    assert moved.caller.principal_id == f"group:{store.group_id('Workflow-Service')}"


def test_cache_ttl_is_the_configured_reuse_time() -> None:
    """An open event stream re-runs its key check at least this often."""
    service = AccessService(
        InMemoryAccessStore(),
        AccessServiceOptions(environment="dev", cache_ttl=timedelta(seconds=7)),
    )

    assert service.cache_ttl == timedelta(seconds=7)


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


def _with_another_secret(raw_key: str) -> str:
    """Return ``raw_key`` with its key ID kept and a fresh random secret."""
    return f"{raw_key.partition('.')[0]}.{generate_key('dev').raw_key.partition('.')[2]}"


@pytest.mark.asyncio
async def test_wrong_secrets_for_one_key_read_the_store_once_within_five_seconds(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """Kills a store read per guess, which lets one known key ID drain the access pool."""
    store, raw_keys = corpus_store
    service = _service(store, clock)

    for _ in range(50):
        with pytest.raises(HarborAuthError, match=INVALID_KEY_MESSAGE):
            await service.context_for_key(_with_another_secret(raw_keys["hr.user"]))
    reads_within_five_seconds = store.calls["load_key"]
    clock.advance(6)
    with pytest.raises(HarborAuthError):
        await service.context_for_key(_with_another_secret(raw_keys["hr.user"]))

    assert reads_within_five_seconds == 1
    assert store.calls["load_key"] == 2


@pytest.mark.asyncio
async def test_revoked_key_reads_the_store_once_within_five_seconds(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """Kills a rejection remembered for a wrong secret only."""
    store, raw_keys = corpus_store
    store.revoke_key("hr.user", CANARY_ISSUED_AT)
    service = _service(store, clock)

    for _ in range(3):
        with pytest.raises(HarborAuthError, match=INVALID_KEY_MESSAGE):
            await service.context_for_key(raw_keys["hr.user"])

    assert store.calls["load_key"] == 1


@pytest.mark.asyncio
async def test_wrong_secrets_never_lock_out_the_right_key(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """Kills a rejection remembered by key ID alone: key IDs are listed, so anyone could send one."""
    store, raw_keys = corpus_store
    service = _service(store, clock)
    with pytest.raises(HarborAuthError):
        await service.context_for_key(_with_another_secret(raw_keys["hr.user"]))

    access = await service.context_for_key(raw_keys["hr.user"])

    assert access.key_id == store.key_id("hr.user")


class _StoreThatHoldsUnknownKeys(InMemoryAccessStore):
    """Holds each ``load_key`` of a key it does not store until ``release`` is set.

    Attributes:
        held: Number of loads held so far.
    """

    def __init__(self) -> None:
        super().__init__()
        self.held = 0
        self.release = asyncio.Event()

    async def load_key(self, key_id: ApiKeyId) -> LoadedKey | None:
        loaded = await super().load_key(key_id)
        if loaded is None:
            self.held += 1
            await self.release.wait()
        return loaded


@pytest.mark.asyncio
async def test_flood_of_unknown_keys_leaves_recently_verified_keys_served(
    clock: FakeClock,
) -> None:
    """A caller in good standing is still served while invented keys fill their share of reads.

    Kills the mutants: no bound on the reads invented keys hold, and the bound applied to a
    key verified lately, whose context runs out every minute.
    """
    store, raw_keys = _StoreThatHoldsUnknownKeys.from_corpus(
        CANARY_CORPUS, issued_at=CANARY_ISSUED_AT
    )
    service = _service(store, clock)
    await service.context_for_key(raw_keys["hr.user"])
    clock.advance(61)
    flood = [
        asyncio.create_task(service.context_for_key(generate_key("dev").raw_key)) for _ in range(20)
    ]
    try:
        await asyncio.sleep(0.01)
        held = store.held

        access = await asyncio.wait_for(service.context_for_key(raw_keys["hr.user"]), timeout=0.5)
    finally:
        store.release.set()
        await asyncio.gather(*flood, return_exceptions=True)

    assert held == access_service.UNVERIFIED_KEY_READS
    assert access.key_id == store.key_id("hr.user")


@pytest.mark.asyncio
async def test_unverified_key_is_unavailable_when_no_read_frees_up_in_time(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kills an endless wait for a read, and a place that is never given back."""
    monkeypatch.setattr(access_service, "UNVERIFIED_KEY_WAIT", timedelta(seconds=0.02))
    store, raw_keys = _StoreThatHoldsUnknownKeys.from_corpus(
        CANARY_CORPUS, issued_at=CANARY_ISSUED_AT
    )
    service = _service(store, clock)
    flood = [
        asyncio.create_task(service.context_for_key(generate_key("dev").raw_key))
        for _ in range(access_service.UNVERIFIED_KEY_READS)
    ]
    try:
        await asyncio.sleep(0.01)
        reads_before = store.calls["load_key"]
        with pytest.raises(KeyChecksBusyError):
            await asyncio.wait_for(service.context_for_key(raw_keys["hr.user"]), timeout=0.5)
        reads_after = store.calls["load_key"]
    finally:
        store.release.set()
        await asyncio.gather(*flood, return_exceptions=True)

    access = await service.context_for_key(raw_keys["hr.user"])
    assert reads_after == reads_before
    assert access.key_id == store.key_id("hr.user")


@pytest.mark.asyncio
async def test_failed_reads_give_their_place_back(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kills a place released only after a read that succeeds, which one outage would use up."""
    monkeypatch.setattr(access_service, "UNVERIFIED_KEY_WAIT", timedelta(seconds=0.02))
    store, raw_keys = corpus_store
    service = _service(store, clock)
    store.fail = True
    for _ in range(access_service.UNVERIFIED_KEY_READS):
        with pytest.raises(HarborAuthorizationUnavailableError):
            await service.context_for_key(raw_keys["hr.user"])
    store.fail = False

    access = await service.context_for_key(raw_keys["hr.user"])

    assert access.key_id == store.key_id("hr.user")


@pytest.mark.asyncio
async def test_context_of_a_moved_key_names_its_old_owner(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """Kills the old owner dropped between the stored key and the caller's access."""
    store, raw_keys = corpus_store
    issued = generate_key("dev")
    owner = Caller(CallerKind.SERVICE, store.group_id("HR"), TenantId("CANARY-TENANT-A"))
    await store.apply(
        KeyIssue(
            ApiKeyId(issued.key_id),
            owner,
            "moved",
            "dev",
            CANARY_ISSUED_AT + timedelta(days=30),
            secret_hash=issued.secret_hash,
            legacy_owner="user-alex",
        ),
        actor=AuditActor("system:migration:0055"),
        at=CANARY_ISSUED_AT,
    )
    service = _service(store, clock)

    moved = await service.context_for_key(issued.raw_key)
    issued_here = await service.context_for_key(raw_keys["hr.user"])

    assert moved.legacy_owner == "user-alex"
    assert moved.caller == owner
    assert issued_here.legacy_owner is None
