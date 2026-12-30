"""The access decision scope: one record per protected request, holding IDs and counts only."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, fields

import pytest

from harborrag_core.contracts.access import AccessOutcome
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
    HarborUnavailableError,
    HarborValidationError,
    TenantRequiredError,
)
from harborrag_core.schemas.ids import ApiKeyId, ProjectId, TenantId
from harborrag_core.security.access_rules import Action, ActionOutcome, Narrowing
from harborrag_core.security.canary_corpus import CANARY_CORPUS, PROJECT_A, canary_project_id
from harborrag_core.security.context import AccessContext
from harborrag_core.security.grants import CallerAccess, Grant, ResourceRef
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import (
    AccessDecision,
    AccessRequest,
    AccessService,
    AccessServiceOptions,
    ContextCache,
    DecisionRecord,
    DropReason,
    Transport,
    access_decision,
    current_operation,
    name_operation,
    note_caller,
    note_check_refusal,
    note_context,
    note_final_check,
    note_invalid_request,
    note_refusal,
)
from harborrag_engine.security.access_admin_reach import raise_unless_allowed

pytestmark = [pytest.mark.unit, pytest.mark.acl]

OPERATION = "search"
ONE_PROJECT = Narrowing(project_ids=frozenset({canary_project_id(PROJECT_A)}))
RECORD_FIELDS = {
    "transport",
    "operation",
    "decision",
    "key_id",
    "caller_kind",
    "caller_id",
    "tenant_id",
    "project_id",
    "grants_count",
    "candidates_before_count",
    "candidates_after_count",
    "dropped",
    "duration_seconds",
}
FORBIDDEN_TYPES = ("Grant", "ResourceRef", "GroupId")


@dataclass
class RecordingAccessTelemetry:
    """Access telemetry that keeps everything it is given.

    Attributes:
        records: Decision records, in the order they were emitted.
        key_ids: Keys reported as identified, in order.
        lookups: Context lookups as cache result and seconds.
    """

    records: list[DecisionRecord] = field(default_factory=list)
    key_ids: list[ApiKeyId] = field(default_factory=list)
    lookups: list[tuple[ContextCache, float]] = field(default_factory=list)

    def caller_identified(self, key_id: ApiKeyId) -> None:
        """Keep the key ID."""
        self.key_ids.append(key_id)

    def record_decision(self, record: DecisionRecord) -> None:
        """Keep the record."""
        self.records.append(record)

    def record_context_lookup(self, *, cache: ContextCache, seconds: float) -> None:
        """Keep the lookup."""
        self.lookups.append((cache, seconds))


@pytest.fixture
def telemetry() -> RecordingAccessTelemetry:
    """A telemetry that records every decision."""
    return RecordingAccessTelemetry()


@pytest.fixture
def store() -> InMemoryAccessStore:
    """An in-memory access store built from the canary corpus."""
    built, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS)
    return built


async def _caller(store: InMemoryAccessStore, name: str) -> CallerAccess:
    """Load the caller behind the canary key ``name``."""
    loaded = await store.load_key(store.key_id(name))
    assert loaded is not None
    return CallerAccess(
        caller=loaded.caller,
        key_id=loaded.key_id,
        group_ids=loaded.group_ids,
        grants=loaded.grants,
        key_expires_at=loaded.expires_at,
    )


def _context(access: CallerAccess) -> AccessContext:
    """Build the context a check of ``access`` in its own tenant gives."""
    return AccessContext(principal_id=access.caller.principal_id, tenant_id=access.caller.tenant_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        pytest.param(None, AccessDecision.ALLOWED, id="allowed"),
        pytest.param(HarborNotFoundError("not found"), AccessDecision.NOT_FOUND, id="not_found"),
        pytest.param(
            HarborAuthError("forbidden", forbidden=True), AccessDecision.FORBIDDEN, id="forbidden"
        ),
        pytest.param(
            HarborAuthorizationUnavailableError("permission store unavailable"),
            AccessDecision.UNAVAILABLE,
            id="unavailable",
        ),
        pytest.param(
            HarborAuthError("invalid API key"),
            AccessDecision.UNAUTHENTICATED,
            id="unauthenticated",
        ),
        pytest.param(
            TenantRequiredError("tenant_id is required"),
            AccessDecision.TENANT_REQUIRED,
            id="tenant_required",
        ),
    ],
)
async def test_one_record_per_scope_with_the_matching_decision(
    store: InMemoryAccessStore,
    telemetry: RecordingAccessTelemetry,
    error: Exception | None,
    expected: AccessDecision,
) -> None:
    """Kills: no record when the block raises; the exception swallowed."""
    access = await _caller(store, "hr.user")

    async def protected_request() -> None:
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            if expected is not AccessDecision.UNAUTHENTICATED:
                note_caller(access)
            if error is not None:
                raise error
            note_context(_context(access), Narrowing())

    if error is None:
        await protected_request()
    else:
        with pytest.raises(type(error)) as raised:
            await protected_request()
        assert raised.value is error
    assert [record.decision for record in telemetry.records] == [expected]


@pytest.mark.asyncio
async def test_nested_scopes_emit_once(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: a nested open that emits its own record, so every MCP call counts twice."""
    access = await _caller(store, "hr.user")

    async with access_decision(telemetry, transport=Transport.MCP, operation=OPERATION):
        async with access_decision(telemetry, transport=Transport.MCP, operation=OPERATION):
            note_caller(access)
        async with access_decision(telemetry, transport=Transport.MCP, operation="read_document"):
            note_context(_context(access), ONE_PROJECT)
            note_final_check(kept=2, dropped={DropReason.OUT_OF_SCOPE: 1})

    [record] = telemetry.records
    assert record.operation == OPERATION
    assert record.decision is AccessDecision.ALLOWED
    assert record.key_id == access.key_id
    assert record.tenant_id == access.caller.tenant_id
    assert record.project_id == canary_project_id(PROJECT_A)
    assert (record.candidates_before_count, record.candidates_after_count) == (3, 2)
    assert record.dropped == {DropReason.OUT_OF_SCOPE: 1}


@pytest.mark.asyncio
async def test_concurrent_scopes_do_not_share_notes(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: a module global in place of the ContextVar."""
    hr_user = await _caller(store, "hr.user")
    eng_user = await _caller(store, "eng.user")
    both_opened = asyncio.Barrier(2)

    async def protected_request(
        access: CallerAccess, *, kept: int, dropped: Mapping[DropReason, int]
    ) -> None:
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            await both_opened.wait()
            note_caller(access)
            note_context(_context(access), Narrowing())
            await both_opened.wait()
            note_final_check(kept=kept, dropped=dropped)
            await both_opened.wait()

    await asyncio.gather(
        protected_request(hr_user, kept=3, dropped={DropReason.OUT_OF_SCOPE: 2}),
        protected_request(eng_user, kept=5, dropped={}),
    )

    assert len(telemetry.records) == 2
    by_key = {record.key_id: record for record in telemetry.records}
    assert (by_key[hr_user.key_id].candidates_after_count, by_key[hr_user.key_id].dropped) == (
        3,
        {DropReason.OUT_OF_SCOPE: 2},
    )
    assert (by_key[eng_user.key_id].candidates_after_count, by_key[eng_user.key_id].dropped) == (
        5,
        {},
    )


@pytest.mark.asyncio
async def test_notes_made_in_child_tasks_reach_the_scope(
    telemetry: RecordingAccessTelemetry,
) -> None:
    """Kills: notes that ``ContextVar.set`` a new holder, which is lost when the child task ends."""

    async def retrieval(kept: int, dropped: Mapping[DropReason, int]) -> None:
        note_final_check(kept=kept, dropped=dropped)

    async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
        await asyncio.gather(
            retrieval(2, {DropReason.OUT_OF_SCOPE: 1}),
            retrieval(3, {DropReason.NOT_ACTIVE: 2}),
        )

    [record] = telemetry.records
    assert (record.candidates_before_count, record.candidates_after_count) == (8, 5)
    assert record.dropped == {DropReason.OUT_OF_SCOPE: 1, DropReason.NOT_ACTIVE: 2}


@pytest.mark.asyncio
async def test_scope_without_an_operation_emits_nothing(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: a record for every HTTP request, so public probes inflate the decision counts."""
    access = await _caller(store, "hr.user")

    async with access_decision(telemetry, transport=Transport.HTTP):
        note_caller(access)
        note_context(_context(access), Narrowing())
    assert telemetry.records == []

    async with access_decision(telemetry, transport=Transport.HTTP):
        name_operation(OPERATION)
        assert current_operation() == OPERATION
        note_caller(access)
    assert [record.operation for record in telemetry.records] == [OPERATION]


@pytest.mark.asyncio
async def test_refusal_wins_over_an_earlier_allowed_context(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: a sticky ``allowed``, which records chat's narrowing 404 as allowed."""
    access = await _caller(store, "hr.user")

    async with access_decision(telemetry, transport=Transport.HTTP, operation="chat"):
        note_caller(access)
        note_context(_context(access), ONE_PROJECT)
        note_check_refusal(HarborNotFoundError("not found"))

    [record] = telemetry.records
    assert record.decision is AccessDecision.NOT_FOUND


@pytest.mark.asyncio
async def test_not_found_after_the_access_check_is_no_access_refusal(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """An unknown chat session, asked for by a caller the check let through, stays allowed.

    Kills: every ``HarborNotFoundError`` counted as an access ``not_found``, which makes
    ordinary wrong IDs look like callers probing outside their grants.
    """
    access = await _caller(store, "hr.user")

    with pytest.raises(HarborNotFoundError):
        async with access_decision(telemetry, transport=Transport.HTTP, operation="chat"):
            note_context(_context(access), Narrowing())
            raise HarborNotFoundError("session not found")

    assert [record.decision for record in telemetry.records] == [AccessDecision.ALLOWED]


@pytest.mark.asyncio
async def test_a_narrower_check_refused_after_an_allowed_one_is_recorded(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: the access service leaving its own not-found to the generic note, which skips it."""
    access = await _caller(store, "hr.user")
    service = AccessService(store, AccessServiceOptions(environment="dev"))
    outside = Narrowing(project_ids=frozenset({ProjectId("prj_unknown")}))

    with pytest.raises(HarborNotFoundError):
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            await service.check_request(access, AccessRequest(Action.SEARCH))
            await service.check_request(access, AccessRequest(Action.SEARCH, narrowing=outside))

    assert [record.decision for record in telemetry.records] == [AccessDecision.NOT_FOUND]


@pytest.mark.asyncio
async def test_a_check_of_a_malformed_tenant_is_recorded_as_an_invalid_request(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: the refused tenant ID left to the transport, which records a known caller allowed."""
    access = await _caller(store, "hr.user")
    service = AccessService(store, AccessServiceOptions(environment="dev"))

    with pytest.raises(HarborValidationError):
        async with access_decision(telemetry, transport=Transport.MCP, operation=OPERATION):
            await service.check_request(access, AccessRequest(Action.SEARCH, TenantId(" ")))

    assert [record.decision for record in telemetry.records] == [AccessDecision.INVALID_REQUEST]


@pytest.mark.asyncio
async def test_an_admin_out_of_reach_is_recorded_as_an_access_refusal(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: the admin service's own reach check left to the generic note, which skips it."""
    context = _context(await _caller(store, "hr.user"))

    with pytest.raises(HarborNotFoundError):
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            note_context(context, Narrowing())
            raise_unless_allowed(ActionOutcome.NOT_FOUND)

    assert [record.decision for record in telemetry.records] == [AccessDecision.NOT_FOUND]


@pytest.mark.asyncio
async def test_an_invalid_request_is_recorded_unless_access_was_refused(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: a refused argument recorded as ``allowed``, or put over an access refusal."""
    context = _context(await _caller(store, "hr.user"))
    for refusal in (None, HarborAuthError("forbidden", forbidden=True)):
        async with access_decision(telemetry, transport=Transport.MCP, operation=OPERATION):
            note_context(context, Narrowing())
            if refusal is not None:
                note_refusal(refusal)
            note_invalid_request()

    assert [record.decision for record in telemetry.records] == [
        AccessDecision.INVALID_REQUEST,
        AccessDecision.FORBIDDEN,
    ]


def test_every_access_outcome_is_a_decision() -> None:
    """Kills: an outcome added to the access check and not here, which no record could hold."""
    assert {outcome.value for outcome in AccessOutcome} == {
        decision.value for decision in AccessDecision
    } - {AccessDecision.INVALID_REQUEST}


@pytest.mark.asyncio
async def test_non_access_errors_leave_the_decision_allowed(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: every 503 recorded as an access ``unavailable``, so a Qdrant outage looks like ACL."""
    access = await _caller(store, "hr.user")

    with pytest.raises(HarborUnavailableError):
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            note_caller(access)
            raise HarborUnavailableError("qdrant")

    [record] = telemetry.records
    assert record.decision is AccessDecision.ALLOWED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed_before", "decision"),
    [(False, AccessDecision.UNAVAILABLE), (True, AccessDecision.ALLOWED)],
    ids=["first_check", "later_check"],
)
async def test_a_cancelled_access_check_is_not_recorded_as_allowed(
    store: InMemoryAccessStore,
    telemetry: RecordingAccessTelemetry,
    monkeypatch: pytest.MonkeyPatch,
    allowed_before: bool,
    decision: AccessDecision,
) -> None:
    """A check cancelled before it decided lets nothing through; a later one changes nothing.

    Kills: the caller noted before the check read as a decision, and a stream's cancelled
    re-check recorded over the access its request was given.
    """
    access = await _caller(store, "hr.user")
    service = AccessService(store, AccessServiceOptions(environment="dev"))

    async def cancelled(*_: object) -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        async with access_decision(telemetry, transport=Transport.MCP, operation=OPERATION):
            if allowed_before:
                note_context(_context(access), Narrowing())
            monkeypatch.setattr(AccessService, "_decide", cancelled)
            await service.check_request(access, AccessRequest(Action.SEARCH))

    assert [record.decision for record in telemetry.records] == [decision]


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed_before", [False, True], ids=["first_check", "narrower_check"])
async def test_an_access_check_that_crashes_is_not_recorded_as_allowed(
    store: InMemoryAccessStore,
    telemetry: RecordingAccessTelemetry,
    monkeypatch: pytest.MonkeyPatch,
    allowed_before: bool,
) -> None:
    """A check that ends in an unexpected error lets nothing through, so it is unavailable.

    Kills: the crash left to the generic note, which records the caller noted before it, or
    the wider check of the same request that passed, as ``allowed``.
    """
    access = await _caller(store, "hr.user")
    service = AccessService(store, AccessServiceOptions(environment="dev"))

    async def crashed(*_: object) -> None:
        raise ValueError("a stored row the rules cannot read")

    with pytest.raises(ValueError, match="cannot read"):
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            if allowed_before:
                await service.check_request(access, AccessRequest(Action.SEARCH))
            monkeypatch.setattr(store, "locate", crashed)
            await service.check_request(access, AccessRequest(Action.SEARCH, narrowing=ONE_PROJECT))

    assert [record.decision for record in telemetry.records] == [AccessDecision.UNAVAILABLE]


@pytest.mark.asyncio
async def test_nothing_decided_is_unavailable(telemetry: RecordingAccessTelemetry) -> None:
    """Kills: ``allowed`` as the fallback when nothing was decided.

    That would count a request that failed before any access check as allowed.
    """
    with pytest.raises(ValueError, match="before any note"):
        async with access_decision(telemetry, transport=Transport.MCP, operation=OPERATION):
            raise ValueError("failed before any note")

    [record] = telemetry.records
    assert record.decision is AccessDecision.UNAVAILABLE


@pytest.mark.asyncio
async def test_a_request_cancelled_before_its_key_is_checked_leaves_no_record(
    telemetry: RecordingAccessTelemetry,
) -> None:
    """A client that hangs up during the key lookup says nothing about the permission store.

    Kills: ``unavailable`` recorded for it, which counts a hang-up as a store outage.
    """
    lookup_started = asyncio.Event()

    async def protected_request() -> None:
        async with access_decision(telemetry, transport=Transport.HTTP):
            name_operation(OPERATION)
            lookup_started.set()
            await asyncio.Event().wait()

    request = asyncio.create_task(protected_request())
    await lookup_started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert telemetry.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "expected"),
    [
        pytest.param(None, AccessDecision.ALLOWED, id="caller_known"),
        pytest.param(
            HarborAuthorizationUnavailableError("permission store unavailable"),
            AccessDecision.UNAVAILABLE,
            id="store_outage_noted",
        ),
    ],
)
async def test_a_request_cancelled_after_a_decision_keeps_its_record(
    store: InMemoryAccessStore,
    telemetry: RecordingAccessTelemetry,
    refusal: Exception | None,
    expected: AccessDecision,
) -> None:
    """Kills: every cancelled request left out, which hides decisions and a real outage."""
    access = await _caller(store, "hr.user")

    with pytest.raises(asyncio.CancelledError):
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            if refusal is None:
                note_caller(access)
            else:
                note_refusal(refusal)
            raise asyncio.CancelledError

    assert [record.decision for record in telemetry.records] == [expected]


@pytest.mark.asyncio
async def test_a_task_that_outlives_its_request_writes_nothing_into_the_closed_scope(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """A task left running copied the request's scope and reports outside it once it closed.

    Kills: the notes still taken after the record was emitted, which reports the late caller
    to the telemetry, and the closed request's operation still named for the late work.
    """
    access = await _caller(store, "hr.user")
    request_ended = asyncio.Event()

    async def late_work() -> str | None:
        await request_ended.wait()
        note_caller(access)
        return current_operation()

    async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
        late = asyncio.create_task(late_work())
    request_ended.set()

    assert await late is None
    assert telemetry.key_ids == []
    assert [record.key_id for record in telemetry.records] == [None]


@pytest.mark.asyncio
async def test_a_scope_opened_after_its_request_ended_emits_its_own_record(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: a scope nested in the closed one, whose decision is then lost."""
    access = await _caller(store, "hr.user")
    request_ended = asyncio.Event()

    async def late_request() -> None:
        await request_ended.wait()
        async with access_decision(telemetry, transport=Transport.SDK, operation="read_document"):
            note_caller(access)

    async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
        late = asyncio.create_task(late_request())
    request_ended.set()
    await late

    assert [(record.operation, record.decision) for record in telemetry.records] == [
        (OPERATION, AccessDecision.UNAVAILABLE),
        ("read_document", AccessDecision.ALLOWED),
    ]


@pytest.mark.asyncio
async def test_record_holds_ids_and_counts_only(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: grants or group IDs added to the record, which would log the grants a caller has."""
    access = await _caller(store, "hr.user")
    assert access.grants and access.group_ids

    async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
        note_caller(access)
        note_context(_context(access), ONE_PROJECT)
        note_final_check(kept=1, dropped={DropReason.OUT_OF_SCOPE: 1})

    assert {record_field.name for record_field in fields(DecisionRecord)} == RECORD_FIELDS
    for record_field in fields(DecisionRecord):
        assert not [name for name in FORBIDDEN_TYPES if name in str(record_field.type)]
    [record] = telemetry.records
    values = [getattr(record, record_field.name) for record_field in fields(record)]
    assert not [value for value in values if isinstance(value, Grant | ResourceRef | tuple)]
    assert not {value for value in values if isinstance(value, str)} & access.group_ids
    assert record.grants_count == len(access.grants)


@pytest.mark.asyncio
async def test_tenant_is_recorded_only_after_the_decision_reached_it(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: a tenant taken from the request or the caller before the decision reached it."""
    access = await _caller(store, "hr.user")

    with pytest.raises(HarborNotFoundError):
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            note_caller(access)
            raise HarborNotFoundError("not found")

    [record] = telemetry.records
    assert record.decision is AccessDecision.NOT_FOUND
    assert record.tenant_id is None
    assert record.project_id is None


@pytest.mark.asyncio
async def test_a_later_check_without_a_project_keeps_the_one_noted(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Kills: the timed key check of an open stream clearing the project the request named."""
    context = _context(await _caller(store, "hr.user"))
    async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
        note_context(context, ONE_PROJECT)
        note_context(context, Narrowing())

    [record] = telemetry.records
    assert record.project_id == canary_project_id(PROJECT_A)


@pytest.mark.asyncio
async def test_counts_add_up_across_retrievals(telemetry: RecordingAccessTelemetry) -> None:
    """Each final check adds its kept and dropped candidates to the one record."""
    async with access_decision(telemetry, transport=Transport.SDK, operation=OPERATION):
        note_final_check(kept=4, dropped={DropReason.OUT_OF_SCOPE: 1})
        note_final_check(kept=0, dropped={DropReason.OUT_OF_SCOPE: 2, DropReason.MALFORMED: 1})
        note_final_check(kept=3, dropped={})

    [record] = telemetry.records
    assert (record.candidates_before_count, record.candidates_after_count) == (11, 7)
    assert record.dropped == {DropReason.OUT_OF_SCOPE: 3, DropReason.MALFORMED: 1}
    assert record.duration_seconds >= 0
    with pytest.raises(TypeError):
        record.dropped[DropReason.NOT_ACTIVE] = 1


@pytest.mark.asyncio
async def test_caller_identified_once_per_scope(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """A scope reports its caller once, however many times the caller is noted."""
    access = await _caller(store, "hr.user")

    async with access_decision(telemetry, transport=Transport.MCP, operation=OPERATION):
        note_caller(access)
        async with access_decision(telemetry, transport=Transport.MCP, operation=OPERATION):
            note_caller(access)
        note_caller(access)
    async with access_decision(telemetry, transport=Transport.MCP, operation=OPERATION):
        note_caller(access)

    assert telemetry.key_ids == [access.key_id, access.key_id]


@pytest.mark.asyncio
async def test_notes_outside_a_scope_do_nothing(
    store: InMemoryAccessStore, telemetry: RecordingAccessTelemetry
) -> None:
    """Notes made with no scope open are dropped and never reach a later scope."""
    access = await _caller(store, "hr.user")

    name_operation(OPERATION)
    note_caller(access)
    note_context(_context(access), ONE_PROJECT)
    note_final_check(kept=2, dropped={DropReason.OUT_OF_SCOPE: 1})
    note_refusal(HarborNotFoundError("not found"))
    assert current_operation() is None

    async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
        pass

    [record] = telemetry.records
    assert record.decision is AccessDecision.UNAVAILABLE
    assert (record.key_id, record.tenant_id, record.candidates_before_count) == (None, None, 0)
    assert telemetry.key_ids == []
