"""The access service feeds the decision scope: context lookups, the caller and the tenant."""

from __future__ import annotations

from datetime import timedelta

import pytest

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
)
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import Action, Narrowing
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    PROJECT_A,
    TENANT_A,
    TENANT_B,
    canary_project_id,
)
from harborrag_core.security.grants import CallerKind
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import (
    AccessDecision,
    AccessRequest,
    AccessService,
    AccessServiceOptions,
    ContextCache,
    Transport,
    access_decision,
)

from .fake_clock import FakeClock
from .test_access_decision import RecordingAccessTelemetry

pytestmark = [pytest.mark.unit, pytest.mark.acl]

OPERATION = "search"


@pytest.fixture
def clock() -> FakeClock:
    """A fake clock the test advances by hand."""
    return FakeClock()


@pytest.fixture
def corpus_store() -> tuple[InMemoryAccessStore, dict[str, str]]:
    """An in-memory access store from the canary corpus, with each corpus key's raw key."""
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    return store, dict(raw_keys)


def _service(
    store: InMemoryAccessStore, clock: FakeClock, telemetry: RecordingAccessTelemetry
) -> AccessService:
    """Build an access service over ``store`` that times its lookups into ``telemetry``."""
    return AccessService(
        store,
        AccessServiceOptions(environment="dev"),
        clock=clock.wall,
        monotonic=clock.monotonic,
        telemetry=telemetry,
    )


@pytest.mark.asyncio
async def test_context_lookup_records_miss_then_hit(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """The first lookup of a key loads it, the second is served from the cache."""
    store, raw_keys = corpus_store
    telemetry = RecordingAccessTelemetry()
    service = _service(store, clock, telemetry)

    await service.context_for_key(raw_keys["hr.user"])
    await service.context_for_key(raw_keys["hr.user"])

    assert [cache for cache, _ in telemetry.lookups] == [ContextCache.MISS, ContextCache.HIT]
    assert all(seconds >= 0 for _, seconds in telemetry.lookups)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["malformed", "unknown", "unknown_again", "wrong_secret", "store_down", "expired_in_cache"],
)
async def test_rejected_and_failed_lookups_record_no_latency(
    case: str,
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]],
    clock: FakeClock,
) -> None:
    """A lookup that rejects the key or cannot read the store is timed nowhere.

    Its decision record carries it instead.
    """
    store, raw_keys = corpus_store
    telemetry = RecordingAccessTelemetry()
    service = _service(store, clock, telemetry)
    raw = raw_keys["hr.user"]
    refusal: type[Exception] = HarborAuthError
    if case == "malformed":
        raw = "not-a-key"
    elif case in {"unknown", "unknown_again"}:
        raw = generate_key("dev").raw_key
    elif case == "wrong_secret":
        raw = raw[:-1] + ("A" if raw[-1] != "A" else "B")
    elif case == "store_down":
        store.fail = True
        refusal = HarborAuthorizationUnavailableError
    else:
        store.set_key_expiry("hr.user", CANARY_ISSUED_AT + timedelta(seconds=30))
        await service.context_for_key(raw)
        telemetry.lookups.clear()
        clock.now += timedelta(seconds=31)

    for _ in range(2 if case == "unknown_again" else 1):
        with pytest.raises(refusal):
            await service.context_for_key(raw)

    assert telemetry.lookups == []


@pytest.mark.asyncio
async def test_check_request_notes_the_caller_and_the_decided_tenant(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """Kills: the notes missing, which leaves an empty record."""
    store, raw_keys = corpus_store
    telemetry = RecordingAccessTelemetry()
    service = _service(store, clock, telemetry)

    async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
        access = await service.context_for_key(raw_keys["hr.user"])
        await service.check_request(
            access,
            AccessRequest(
                Action.SEARCH,
                narrowing=Narrowing(project_ids=frozenset({canary_project_id(PROJECT_A)})),
            ),
        )

    [record] = telemetry.records
    assert record.key_id == store.key_id("hr.user")
    assert record.caller_kind is CallerKind.USER
    assert record.caller_id == store.user_id("hr.user")
    assert record.tenant_id == TENANT_A
    assert record.project_id == PROJECT_A
    assert record.grants_count == 3
    assert record.decision is AccessDecision.ALLOWED


@pytest.mark.asyncio
async def test_forged_tenant_is_never_recorded(
    corpus_store: tuple[InMemoryAccessStore, dict[str, str]], clock: FakeClock
) -> None:
    """Kills: the tenant noted from the request before the decision.

    That would put an attacker-chosen tenant into logs and metric labels.
    """
    store, raw_keys = corpus_store
    telemetry = RecordingAccessTelemetry()
    service = _service(store, clock, telemetry)

    with pytest.raises(HarborNotFoundError):
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            access = await service.context_for_key(raw_keys["hr.user"])
            await service.check_request(
                access, AccessRequest(Action.SEARCH, tenant_id=TenantId(TENANT_B))
            )

    [record] = telemetry.records
    assert record.decision is AccessDecision.NOT_FOUND
    assert record.key_id == store.key_id("hr.user")
    assert record.tenant_id is None
    assert TENANT_B not in repr(record)
