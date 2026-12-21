"""A search adds the candidates its final checks kept and dropped to the request's decision."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

import pytest
from test_retrieval_final_check import (
    ACCESS,
    RankedVectors,
    RecordingTelemetry,
    _hit,
    _service,
    _store,
    _visible,
)

from harborrag_core.models.rerank import HarborRerankRequest
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_engine.retrieval.service.contracts import RetrievalOptions
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.security import (
    AccessService,
    AccessServiceOptions,
    ContextCache,
    DecisionRecord,
    DropReason,
    Transport,
    access_decision,
    note_final_check,
)
from harborrag_engine.testing.retrieval_fakes import policy, resources

pytestmark = [pytest.mark.unit, pytest.mark.acl]

SUPERSEDED = range(5)
"""The five hits, ranked first, whose version a newer one replaced."""
REPEATED = range(5, 30)
"""Hits that repeat one passage, so the first window holds one distinct hit and widens."""
SINK_DOWN = "access telemetry sink is down"
RETRIEVAL_LOGGER = "harborrag.engine.retrieval.service.service"
COUNTER_MESSAGE = "collector-9.example.internal refused the drop count"
"""Text a failing drop counter puts in its error; no log may repeat it."""


class UnaddableCount:
    """A drop count that no other count can be added to, so the request's tally breaks."""

    def __add__(self, other: object) -> int:
        """Refuse the addition."""
        raise TypeError("the count cannot be added")

    __radd__ = __add__


UNADDABLE_COUNT: int = UnaddableCount()  # type: ignore[assignment]  # breaks the tally on purpose


@dataclass
class RecordingAccessTelemetry:
    """Access telemetry that keeps every decision record.

    Attributes:
        records: Decision records, in the order they were emitted.
    """

    records: list[DecisionRecord] = field(default_factory=list)

    def caller_identified(self, key_id: ApiKeyId) -> None:
        """Ignore the key."""
        del key_id

    def record_decision(self, record: DecisionRecord) -> None:
        """Keep the record."""
        self.records.append(record)

    def record_context_lookup(self, *, cache: ContextCache, seconds: float) -> None:
        """Ignore the lookup."""
        del cache, seconds


class BrokenAccessTelemetry:
    """Access telemetry whose every method raises, like a sink that is down."""

    def caller_identified(self, key_id: ApiKeyId) -> None:
        """Fail to count the key."""
        raise RuntimeError(SINK_DOWN)

    def record_decision(self, record: DecisionRecord) -> None:
        """Fail to export the record."""
        raise RuntimeError(SINK_DOWN)

    def record_context_lookup(self, *, cache: ContextCache, seconds: float) -> None:
        """Fail to time the lookup."""
        raise RuntimeError(SINK_DOWN)


class CounterDownError(RuntimeError):
    """A drop counter that cannot be written."""


class FailingDropCounter(RecordingTelemetry):
    """Retrieval telemetry whose drop counter raises ``CounterDownError``."""

    def record_final_check_drops(self, dropped: Mapping[DropReason, int]) -> None:
        """Fail to count the drops."""
        del dropped
        raise CounterDownError(COUNTER_MESSAGE)


def _widening_search(
    retrieval_telemetry: RecordingTelemetry | None = None,
) -> tuple[RankedVectors, RecordingTelemetry, RuntimeRetrievalService]:
    """Build a search over fifty hits, five superseded, whose first window widens.

    Args:
        retrieval_telemetry: Where the search counts its drops, else a new recording one.

    Returns:
        The ranked vectors, the retrieval telemetry and the service that searches them.
    """
    ranking = [
        _hit(index, content_hash="same") if index in REPEATED else _hit(index)
        for index in range(50)
    ]
    vectors = RankedVectors(ranking)
    if retrieval_telemetry is None:
        retrieval_telemetry = RecordingTelemetry()
    service = _service(vectors, _store(50, superseded=SUPERSEDED), telemetry=retrieval_telemetry)
    return vectors, retrieval_telemetry, service


@pytest.mark.asyncio
async def test_search_drop_counts_reach_the_record() -> None:
    """Kills: ``note_final_check`` missing; drops noted on every widening pass.

    Fifty hits, five of them superseded, with ``top_k=10``. The first window repeats one
    passage, so the search widens and its second pass sees the five superseded hits again.
    """
    vectors, retrieval_telemetry, service = _widening_search()
    telemetry = RecordingAccessTelemetry()

    async with access_decision(telemetry, transport=Transport.SDK, operation="search"):
        report = await service.retrieve("timeouts", tenant_id="tenant-1", top_k=10, access=ACCESS)

    assert len(report.results) == 10
    assert len(vectors.window_sizes()) == 2
    [record] = telemetry.records
    assert record.dropped == {DropReason.NOT_ACTIVE: 5}
    assert record.candidates_after_count == record.candidates_before_count - 5
    assert (record.candidates_before_count, record.candidates_after_count) == (15, 10)
    assert retrieval_telemetry.drops == [{DropReason.NOT_ACTIVE: 5}]


class RerankerDownError(RuntimeError):
    """A rerank model that does not answer."""


class FailingRerankClient:
    """A rerank client whose every call fails."""

    async def arerank(self, *, request: HarborRerankRequest) -> None:
        """Fail to rerank."""
        raise RerankerDownError


@pytest.mark.asyncio
async def test_a_failed_rerank_still_leaves_the_final_checks_counts() -> None:
    """The final check is done before the reranker runs, so its counts stand when that fails.

    Kills: the counts noted after the rerank, which records a request that dropped
    candidates as one that checked none, and hides those drops from the drift alert.
    """
    retrieval_telemetry = RecordingTelemetry()
    store = _store(10, superseded=range(2))
    service = RuntimeRetrievalService(
        resources=replace(
            resources(
                vectors=RankedVectors(_hit(index) for index in range(10)),
                access=AccessService(store, AccessServiceOptions(environment="dev")),
            ),
            rerank_client=FailingRerankClient(),  # type: ignore[arg-type]  # structural double
        ),
        policy=policy(),
        telemetry=retrieval_telemetry,
    )
    telemetry = RecordingAccessTelemetry()

    with pytest.raises(RerankerDownError):
        async with access_decision(telemetry, transport=Transport.SDK, operation="search"):
            await service.retrieve(
                "timeouts",
                tenant_id="tenant-1",
                top_k=3,
                options=RetrievalOptions(rerank=True),
                access=ACCESS,
            )

    [record] = telemetry.records
    assert record.dropped == {DropReason.NOT_ACTIVE: 2}
    assert record.candidates_after_count > 0
    assert retrieval_telemetry.drops == [{DropReason.NOT_ACTIVE: 2}]


@pytest.mark.asyncio
async def test_failing_access_telemetry_leaves_the_search_answer_unchanged() -> None:
    """Kills: ``record_decision`` unguarded on scope exit; ``note_final_check`` unguarded.

    Every sink method raises. An earlier note also left a drop count that the request's
    tally cannot add, so the search's own note fails too. The search answers exactly as it
    does with recording working, and the retrieval drop counter still gets its one call.
    """
    _, _, working_service = _widening_search()
    async with access_decision(
        RecordingAccessTelemetry(), transport=Transport.SDK, operation="search"
    ):
        working = await working_service.retrieve(
            "timeouts", tenant_id="tenant-1", top_k=10, access=ACCESS
        )
    _, retrieval_telemetry, service = _widening_search()

    async with access_decision(
        BrokenAccessTelemetry(), transport=Transport.SDK, operation="search"
    ):
        note_final_check(kept=0, dropped={DropReason.NOT_ACTIVE: UNADDABLE_COUNT})
        failing = await service.retrieve("timeouts", tenant_id="tenant-1", top_k=10, access=ACCESS)

    assert _visible(failing) == _visible(working)
    assert len(failing.results) == 10
    assert retrieval_telemetry.drops == [{DropReason.NOT_ACTIVE: 5}]


@pytest.mark.asyncio
async def test_failing_drop_counter_leaves_the_answer_and_the_record_counts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drop counter that raises changes neither the search answer nor the record's counts.

    The failure is logged once, at WARNING, by its error type. The counter's message, which
    may name a host, appears in no log.

    Kills: the drop counter called unguarded, so the search raises and loses its answer and
    the record its counts; the record's counts noted only after the counter returns, so a
    failing counter loses them; the failure swallowed without a log; the failure logged with
    its message.
    """
    _, _, working_service = _widening_search()
    async with access_decision(
        RecordingAccessTelemetry(), transport=Transport.SDK, operation="search"
    ):
        working = await working_service.retrieve(
            "timeouts", tenant_id="tenant-1", top_k=10, access=ACCESS
        )
    _, _, service = _widening_search(FailingDropCounter())
    telemetry = RecordingAccessTelemetry()

    with caplog.at_level(logging.WARNING, logger=RETRIEVAL_LOGGER):
        async with access_decision(telemetry, transport=Transport.SDK, operation="search"):
            failing = await service.retrieve(
                "timeouts", tenant_id="tenant-1", top_k=10, access=ACCESS
            )

    assert _visible(failing) == _visible(working)
    [record] = telemetry.records
    assert record.dropped == {DropReason.NOT_ACTIVE: 5}
    assert (record.candidates_before_count, record.candidates_after_count) == (15, 10)
    warnings = [
        logged
        for logged in caplog.records
        if logged.name == RETRIEVAL_LOGGER and logged.levelno >= logging.WARNING
    ]
    assert [(logged.levelname, logged.__dict__["error_type"]) for logged in warnings] == [
        ("WARNING", "CounterDownError")
    ]
    assert COUNTER_MESSAGE not in caplog.text


class _RaisingHandler(logging.Handler):
    """A host's log handler that lets its own failure out."""

    def emit(self, record: logging.LogRecord) -> None:
        """Fail to write the record."""
        raise CounterDownError(COUNTER_MESSAGE)


@pytest.mark.asyncio
async def test_a_failing_drop_counter_and_log_handler_leave_the_answer() -> None:
    """Kills: the warning about a failed count unguarded, so its handler aborts the search."""
    _, _, service = _widening_search(FailingDropCounter())
    logger = logging.getLogger(RETRIEVAL_LOGGER)
    handler = _RaisingHandler(level=logging.WARNING)
    logger.addHandler(handler)
    try:
        report = await service.retrieve("timeouts", tenant_id="tenant-1", top_k=10, access=ACCESS)
    finally:
        logger.removeHandler(handler)

    assert len(report.results) == 10
