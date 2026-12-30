"""A failing access telemetry never changes an access answer: allow, deny, 503 or the access."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import pytest

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
)
from harborrag_core.schemas.ids import ApiKeyId, TenantId
from harborrag_core.security.access_rules import Action, Narrowing
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    PROJECT_A,
    TENANT_B,
    canary_project_id,
)
from harborrag_core.security.context import AccessContext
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
    note_context,
    note_final_check,
)

from .fake_clock import FakeClock
from .test_access_decision import RecordingAccessTelemetry

pytestmark = [pytest.mark.unit, pytest.mark.acl]

OPERATION = "search"
DECISION_LOGGER = "harborrag.engine.security.decision"
SINK_MESSAGE = "collector-7.example.internal refused the export"
"""Text a failing sink puts in its error; no log may repeat it."""
UNUSABLE_NARROWING = Narrowing(project_ids=None)  # type: ignore[arg-type]  # cannot be read
UNADDABLE_COUNT: int = None  # type: ignore[assignment]  # a count that cannot be added
ONE_PROJECT = Narrowing(project_ids=frozenset({canary_project_id(PROJECT_A)}))
REQUESTS = {
    "allowed": AccessRequest(Action.SEARCH, narrowing=ONE_PROJECT),
    "not_found": AccessRequest(Action.SEARCH, tenant_id=TenantId(TENANT_B)),
    "unavailable": AccessRequest(Action.SEARCH, narrowing=ONE_PROJECT),
}
"""One ``check_request`` per answer: allowed, refused as not found, and a store outage."""
ACCESS_ERRORS = (HarborAuthError, HarborNotFoundError, HarborAuthorizationUnavailableError)


class SinkDownError(RuntimeError):
    """A telemetry sink that cannot be written."""


class UnclassifiableRefusalError(HarborAuthError):
    """An authentication refusal whose kind cannot be read, so noting it fails."""

    @property
    def forbidden(self) -> bool:
        """Fail to tell an unauthenticated caller from a forbidden one."""
        raise SinkDownError(SINK_MESSAGE)

    @forbidden.setter
    def forbidden(self, value: bool) -> None:
        """Ignore the kind the constructor sets."""
        del value


@dataclass
class FailingAccessTelemetry(RecordingAccessTelemetry):
    """Access telemetry whose named methods raise, and that records through the others.

    Attributes:
        failing: Names of the methods that raise ``SinkDownError``.
        raised: The failing methods that were called and raised, in call order.
    """

    failing: frozenset[str] = field(default_factory=frozenset)
    raised: list[str] = field(default_factory=list)

    def caller_identified(self, key_id: ApiKeyId) -> None:
        """Raise when failing, else keep the key ID."""
        self._fail_if("caller_identified")
        super().caller_identified(key_id)

    def record_decision(self, record: DecisionRecord) -> None:
        """Raise when failing, else keep the record."""
        self._fail_if("record_decision")
        super().record_decision(record)

    def record_context_lookup(self, *, cache: ContextCache, seconds: float) -> None:
        """Raise when failing, else keep the lookup."""
        self._fail_if("record_context_lookup")
        super().record_context_lookup(cache=cache, seconds=seconds)

    def _fail_if(self, method: str) -> None:
        """Raise ``SinkDownError`` when ``method`` is one of the failing ones."""
        if method in self.failing:
            self.raised.append(method)
            raise SinkDownError(SINK_MESSAGE)


type Corpus = tuple[InMemoryAccessStore, dict[str, str]]
"""The canary permission store and the raw key of each corpus key."""


@pytest.fixture
def corpus() -> Corpus:
    """A canary store shared by the working and the failing run, so their IDs match."""
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
    return store, dict(raw_keys)


def _service(corpus: Corpus, telemetry: RecordingAccessTelemetry) -> AccessService:
    """Build an access service with its own cache over ``corpus``, timing into ``telemetry``."""
    store, _ = corpus
    clock = FakeClock()
    return AccessService(
        store,
        AccessServiceOptions(environment="dev"),
        clock=clock.wall,
        monotonic=clock.monotonic,
        telemetry=telemetry,
    )


async def _answer(call: Callable[[], Awaitable[object]]) -> object:
    """Return what ``call`` returns, or the type and message of the access error it raises."""
    try:
        return await call()
    except ACCESS_ERRORS as error:
        return type(error), str(error)


async def _key_answer(corpus: Corpus, telemetry: RecordingAccessTelemetry, case: str) -> object:
    """Look a key up as ``case`` says, twice so the cache serves the second, and answer."""
    store, raw_keys = corpus
    service = _service(corpus, telemetry)
    raw = raw_keys["hr.user"]
    store.fail = case == "unavailable"
    if case == "rejected":
        raw = raw[:-1] + ("A" if raw[-1] != "A" else "B")

    async def lookups() -> object:
        first = await service.context_for_key(raw)
        return first, await service.context_for_key(raw)

    return await _answer(lookups)


async def _checked_answer(corpus: Corpus, telemetry: RecordingAccessTelemetry, case: str) -> object:
    """Check the ``case`` request of ``hr.user`` inside a decision scope and answer."""
    store, raw_keys = corpus
    service = _service(corpus, telemetry)
    store.fail = False

    async def checked() -> object:
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            access = await service.context_for_key(raw_keys["hr.user"])
            store.fail = case == "unavailable"
            return await service.check_request(access, REQUESTS[case])

    return await _answer(checked)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["accepted", "rejected", "unavailable"])
async def test_failing_lookup_telemetry_leaves_the_key_answer_unchanged(
    corpus: Corpus, case: str
) -> None:
    """Kills: ``record_context_lookup`` called unguarded, so a valid key fails."""
    telemetry = FailingAccessTelemetry(failing=frozenset({"record_context_lookup"}))

    failing = await _key_answer(corpus, telemetry, case)

    assert failing == await _key_answer(corpus, RecordingAccessTelemetry(), case)
    assert telemetry.raised == (["record_context_lookup"] * 2 if case == "accepted" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(REQUESTS))
async def test_failing_caller_telemetry_leaves_check_request_unchanged(
    corpus: Corpus, case: str
) -> None:
    """Kills: ``caller_identified`` called unguarded, so an allowed request fails."""
    telemetry = FailingAccessTelemetry(failing=frozenset({"caller_identified"}))

    failing = await _checked_answer(corpus, telemetry, case)

    assert failing == await _checked_answer(corpus, RecordingAccessTelemetry(), case)
    assert telemetry.raised == ["caller_identified"]
    [record] = telemetry.records
    assert record.decision is AccessDecision(case)
    assert record.key_id == corpus[0].key_id("hr.user")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(REQUESTS))
async def test_failing_decision_telemetry_leaves_check_request_unchanged(
    corpus: Corpus, case: str
) -> None:
    """Kills: ``record_decision`` called unguarded on scope exit.

    That turns an allowed request into an error and replaces a refusal with the sink's error.
    """
    telemetry = FailingAccessTelemetry(failing=frozenset({"record_decision"}))

    failing = await _checked_answer(corpus, telemetry, case)

    assert failing == await _checked_answer(corpus, RecordingAccessTelemetry(), case)
    assert telemetry.raised == ["record_decision"]
    assert telemetry.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize("note", ["context", "final_check"])
async def test_failing_note_leaves_the_request_answer_unchanged(note: str) -> None:
    """Kills: ``note_final_check`` unguarded; ``note_context`` unguarded.

    Neither note calls a sink. A note whose counts or narrowing cannot be recorded stands
    for a bookkeeping failure, and the request still answers as it would have.
    """
    telemetry = RecordingAccessTelemetry()
    context = AccessContext(principal_id="user:usr_reader", tenant_id=TenantId("tenant-1"))

    async def request(*, recordable: bool) -> str:
        async with access_decision(telemetry, transport=Transport.SDK, operation=OPERATION):
            if note == "context":
                note_context(context, ONE_PROJECT if recordable else UNUSABLE_NARROWING)
            else:
                kept = 1 if recordable else UNADDABLE_COUNT
                note_final_check(kept=kept, dropped={DropReason.NOT_ACTIVE: 1})
            return "answer"

    assert await request(recordable=False) == await request(recordable=True) == "answer"
    assert len(telemetry.records) == 2


@pytest.mark.asyncio
async def test_failing_recording_is_logged_by_type_without_its_message(
    corpus: Corpus, caplog: pytest.LogCaptureFixture
) -> None:
    """Kills: the failure logged with its message; the failure swallowed silently.

    One warning per failed recording names the error's type and what was being recorded.
    The sink's message, which may name hosts or keys, appears nowhere.
    """
    telemetry = FailingAccessTelemetry(
        failing=frozenset({"caller_identified", "record_decision", "record_context_lookup"})
    )
    store, raw_keys = corpus

    with caplog.at_level("WARNING", logger=DECISION_LOGGER):
        answer = await _checked_answer(corpus, telemetry, "allowed")

    assert isinstance(answer, AccessContext)
    warnings = [record for record in caplog.records if record.name == DECISION_LOGGER]
    assert [record.levelname for record in warnings] == ["WARNING"] * 3
    assert sorted(record.__dict__["recording_kind"] for record in warnings) == [
        "caller",
        "context_lookup",
        "decision",
    ]
    assert {record.__dict__["error_type"] for record in warnings} == {"SinkDownError"}
    assert SINK_MESSAGE not in caplog.text
    assert store.key_id("hr.user") not in caplog.text
    assert raw_keys["hr.user"] not in caplog.text


@pytest.mark.asyncio
async def test_failing_refusal_note_leaves_the_request_error_unchanged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A refusal that cannot be noted still leaves the request as the same error.

    The failure is logged once, at WARNING, by its type, and the scope still emits its record.
    The failure's message appears in no log.

    Kills: ``note_refusal`` unguarded, so a failure to note a refusal replaces the request's
    own error, which turns an HTTP 401, 403 or 404 into a 500.
    """
    telemetry = RecordingAccessTelemetry()
    error = UnclassifiableRefusalError("refused")

    with (
        caplog.at_level("WARNING", logger=DECISION_LOGGER),
        pytest.raises(UnclassifiableRefusalError) as raised,
    ):
        async with access_decision(telemetry, transport=Transport.HTTP, operation=OPERATION):
            raise error

    assert raised.value is error
    assert len(telemetry.records) == 1
    warnings = [record for record in caplog.records if record.name == DECISION_LOGGER]
    assert [
        (record.levelname, record.__dict__["recording_kind"], record.__dict__["error_type"])
        for record in warnings
    ] == [("WARNING", "refusal", "SinkDownError")]
    assert SINK_MESSAGE not in caplog.text


class _RaisingHandler(logging.Handler):
    """A host's log handler that lets its own failure out."""

    def emit(self, record: logging.LogRecord) -> None:
        """Fail to write the record."""
        raise SinkDownError(SINK_MESSAGE)


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [None, HarborNotFoundError("not found")], ids=["allow", "deny"])
async def test_a_log_handler_that_raises_changes_no_answer(refusal: Exception | None) -> None:
    """Kills: the fallback log unguarded, so its failure replaces the answer or the refusal."""
    logger = logging.getLogger(DECISION_LOGGER)
    handler = _RaisingHandler()
    telemetry = FailingAccessTelemetry(failing=frozenset({"record_decision"}))
    logger.addHandler(handler)
    answered = False
    try:
        if refusal is None:
            async with access_decision(telemetry, transport=Transport.SDK, operation=OPERATION):
                answered = True
        else:
            with pytest.raises(HarborNotFoundError):
                async with access_decision(telemetry, transport=Transport.SDK, operation=OPERATION):
                    raise refusal
    finally:
        logger.removeHandler(handler)

    assert answered is (refusal is None)
    assert telemetry.raised == ["record_decision"]
