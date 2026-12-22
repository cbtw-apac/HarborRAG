"""Access telemetry: decision counts, context lookup time, final-check drops, log and span."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from types import MappingProxyType
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import CollectorRegistry, generate_latest

from harborrag_core.schemas.ids import ApiKeyId, ProjectId, TenantId
from harborrag_core.security.access_rules import Action, CandidateRef
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    CanaryDocument,
    canary_version_id,
)
from harborrag_core.security.grants import CallerKind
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
)
from harborrag_runtime.observability import model as observability_model
from harborrag_runtime.observability.access_telemetry import (
    ACCESS_LOGGER,
    DECISION_EVENT,
    KEY_ID_ATTRIBUTE,
    RuntimeAccessTelemetry,
)
from harborrag_runtime.observability.model import IngestionTelemetry

pytestmark = [pytest.mark.unit, pytest.mark.acl]

DECISION_FIELDS = (
    "key_id",
    "caller_kind",
    "caller_id",
    "tenant_id",
    "project_id",
    "transport_kind",
    "operation",
    "decision_code",
    "grants_count",
    "candidates_before_count",
    "candidates_after_count",
    "dropped_count",
    "dropped_reason",
    "duration_ms",
)
CONTEXT_DURATION_BUCKETS = (0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2)
OLD_STALE_COUNTER = "harborrag_retrieval_stale_candidates_rejected_total"


@pytest.fixture
def reader() -> InMemoryMetricReader:
    """A metric reader that keeps every point in memory."""
    return InMemoryMetricReader()


@pytest.fixture
def telemetry(reader: InMemoryMetricReader) -> RuntimeAccessTelemetry:
    """Access telemetry on a test meter, logging to the default access logger."""
    return RuntimeAccessTelemetry(meter=MeterProvider(metric_readers=[reader]).get_meter("t"))


@pytest.fixture
def decision_log(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """Capture the access logger directly, whatever another test did to propagation."""
    logger = logging.getLogger(ACCESS_LOGGER)
    level, propagate = logger.level, logger.propagate
    logger.addHandler(caplog.handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        yield caplog
    finally:
        logger.removeHandler(caplog.handler)
        logger.setLevel(level)
        logger.propagate = propagate


@pytest.fixture
def spans() -> InMemorySpanExporter:
    """A span exporter that keeps every finished span in memory."""
    return InMemorySpanExporter()


@pytest.fixture
def tracer(spans: InMemorySpanExporter) -> trace.Tracer:
    """A tracer whose finished spans reach ``spans``."""
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    return provider.get_tracer("test")


def _metrics(reader: InMemoryMetricReader) -> dict[str, Any]:
    """Return every recorded metric, keyed by instrument name."""
    data = reader.get_metrics_data()
    if data is None:
        return {}
    return {
        metric.name: metric
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


def _points(reader: InMemoryMetricReader, name: str) -> dict[tuple[tuple[str, Any], ...], Any]:
    """Return the data points of one instrument, keyed by their sorted attributes."""
    metric = _metrics(reader).get(name)
    if metric is None:
        return {}
    return {
        tuple(sorted(dict(point.attributes or {}).items())): point
        for point in metric.data.data_points
    }


def _record(
    *,
    decision: AccessDecision = AccessDecision.ALLOWED,
    dropped: Mapping[DropReason, int] | None = None,
) -> DecisionRecord:
    """Build a decision record with synthetic IDs."""
    return DecisionRecord(
        transport=Transport.MCP,
        operation="vector_search",
        decision=decision,
        key_id=ApiKeyId("key_synthetic_0001"),
        caller_kind=CallerKind.USER,
        caller_id="usr_synthetic_0001",
        tenant_id=TenantId("CANARY-TENANT-A"),
        project_id=ProjectId("canary-project-a"),
        grants_count=3,
        candidates_before_count=10,
        candidates_after_count=7,
        dropped=MappingProxyType(dict(dropped or {})),
        duration_seconds=0.0125,
    )


def _decision_events(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if getattr(record, "event", None) == DECISION_EVENT]


def test_a_decision_is_one_counter_point_and_one_log_event_with_every_field(
    reader: InMemoryMetricReader,
    telemetry: RuntimeAccessTelemetry,
    decision_log: pytest.LogCaptureFixture,
) -> None:
    """One decision is one counter point and one log event with all fourteen fields.

    Mutant killed: the decision log written with field names outside the safe list, such as
    ``transport`` and ``decision``, which ``log_event`` silently drops.
    """
    telemetry.record_decision(
        _record(dropped={DropReason.OUT_OF_SCOPE: 2, DropReason.NOT_ACTIVE: 1})
    )

    points = _points(reader, "harborrag.access.decisions")
    assert {key: point.value for key, point in points.items()} == {
        (("decision", "allowed"), ("operation", "vector_search"), ("transport", "mcp")): 1
    }
    (event,) = _decision_events(decision_log)
    assert event.name == ACCESS_LOGGER
    assert event.levelno == logging.INFO
    assert {name: getattr(event, name, "<missing>") for name in DECISION_FIELDS} == {
        "key_id": "key_synthetic_0001",
        "caller_kind": "user",
        "caller_id": "usr_synthetic_0001",
        "tenant_id": "CANARY-TENANT-A",
        "project_id": "canary-project-a",
        "transport_kind": "mcp",
        "operation": "vector_search",
        "decision_code": "allowed",
        "grants_count": 3,
        "candidates_before_count": 10,
        "candidates_after_count": 7,
        "dropped_count": 3,
        "dropped_reason": "not_active:1,out_of_scope:2",
        "duration_ms": 12.5,
    }
    assert not hasattr(event, "dropped_fields")


def test_instruments_have_the_names_and_units_the_collector_translates(
    reader: InMemoryMetricReader, telemetry: RuntimeAccessTelemetry
) -> None:
    """The three instruments carry the OTel names and units the dashboards' series come from.

    Mutant killed: the histogram named ``harborrag.access.context_duration``, or its unit
    ``ms``, which renames the Prometheus series the dashboards and alerts query.
    """
    telemetry.record_decision(_record())
    telemetry.record_context_lookup(cache=ContextCache.MISS, seconds=0.002)
    telemetry.record_final_check_drops({DropReason.NOT_ACTIVE: 1}, operation="search")

    metrics = _metrics(reader)
    assert {name: metric.unit for name, metric in metrics.items()} == {
        "harborrag.access.decisions": "1",
        "harborrag.access.context.duration": "s",
        "harborrag.access.final_check.dropped": "1",
    }
    (point,) = metrics["harborrag.access.context.duration"].data.data_points
    assert tuple(point.explicit_bounds) == CONTEXT_DURATION_BUCKETS


def test_context_lookups_are_labelled_by_cache(
    reader: InMemoryMetricReader, telemetry: RuntimeAccessTelemetry
) -> None:
    """A cache hit and a store load each land in their own series."""
    telemetry.record_context_lookup(cache=ContextCache.HIT, seconds=0.0004)
    telemetry.record_context_lookup(cache=ContextCache.MISS, seconds=0.02)
    telemetry.record_context_lookup(cache=ContextCache.MISS, seconds=0.03)

    points = _points(reader, "harborrag.access.context.duration")
    assert {key: point.count for key, point in points.items()} == {
        (("cache", "hit"),): 1,
        (("cache", "miss"),): 2,
    }


def test_final_check_drops_are_counted_by_reason_and_operation(
    reader: InMemoryMetricReader, telemetry: RuntimeAccessTelemetry
) -> None:
    """Each drop reason keeps its own series, so drift and staleness page differently.

    Mutant killed: every reason collapsed into one label, so drift pages as staleness.
    """
    telemetry.record_final_check_drops(
        {DropReason.OUT_OF_SCOPE: 1, DropReason.NOT_ACTIVE: 2}, operation="search"
    )

    points = _points(reader, "harborrag.access.final_check.dropped")
    assert {key: point.value for key, point in points.items()} == {
        (("operation", "search"), ("reason", "out_of_scope")): 1,
        (("operation", "search"), ("reason", "not_active")): 2,
    }


@pytest.mark.asyncio
async def test_drift_on_a_superseded_version_counts_only_as_out_of_scope(
    reader: InMemoryMetricReader, telemetry: RuntimeAccessTelemetry
) -> None:
    """A candidate both outside the scope and superseded counts only as out of scope.

    HR's grant on ``employees`` is revoked after the search, so hr.user's superseded ``employees``
    canary is drift: the vector labels still said hr.user may read it.

    Mutant killed: ``_drop_reason``'s checks swapped, so the version is compared first and
    the drift is counted as staleness, which turns a critical page into a warning.
    """
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS)
    service = AccessService(store, AccessServiceOptions(environment="dev"))
    store.revoke_grant("HR", "employees")
    canary = CanaryDocument("employees", CANARY_DOCUMENT_NAME, "")
    superseded = CandidateRef(
        store.document("employees", CANARY_DOCUMENT_NAME).document_id, canary_version_id(canary, 1)
    )
    ingestion = IngestionTelemetry(registry=CollectorRegistry(), access=telemetry)

    async with access_decision(telemetry, transport=Transport.HTTP, operation="search"):
        access = await service.context_for_key(raw_keys["hr.user"])
        context = await service.check_request(access, AccessRequest(Action.SEARCH))
        assert context.scope is not None
        checked = await service.final_check(context.scope, [superseded], ref=lambda ref: ref)
        ingestion.record_final_check_drops(checked.dropped)

    points = _points(reader, "harborrag.access.final_check.dropped")
    assert {key: point.value for key, point in points.items()} == {
        (("operation", "search"), ("reason", "out_of_scope")): 1
    }


@pytest.mark.asyncio
async def test_ingestion_telemetry_forwards_drops_with_the_current_operation(
    reader: InMemoryMetricReader, telemetry: RuntimeAccessTelemetry
) -> None:
    """Retrieval drops reach the access counter, labelled with the open scope's operation.

    Mutant killed: the forwarding lost, so drops are never counted and the drift alert
    never fires; also the operation not read from the open scope.
    """
    registry = CollectorRegistry()
    ingestion = IngestionTelemetry(registry=registry, access=telemetry)

    async with access_decision(telemetry, transport=Transport.MCP, operation="vector_search"):
        ingestion.record_final_check_drops({DropReason.NOT_ACTIVE: 1})
    ingestion.record_final_check_drops({DropReason.NOT_ACTIVE: 2})

    points = _points(reader, "harborrag.access.final_check.dropped")
    assert {key: point.value for key, point in points.items()} == {
        (("operation", "vector_search"), ("reason", "not_active")): 1,
        (("operation", "none"), ("reason", "not_active")): 2,
    }
    assert OLD_STALE_COUNTER not in generate_latest(registry).decode()


def test_ingestion_telemetry_defaults_to_the_shared_access_telemetry(
    monkeypatch: pytest.MonkeyPatch,
    reader: InMemoryMetricReader,
    telemetry: RuntimeAccessTelemetry,
) -> None:
    """Retrieval built without an access telemetry counts its drops on the process's one."""
    monkeypatch.setattr(observability_model, "shared_access_telemetry", lambda: telemetry)

    IngestionTelemetry(registry=CollectorRegistry()).record_final_check_drops(
        {DropReason.OUT_OF_SCOPE: 1}
    )

    points = _points(reader, "harborrag.access.final_check.dropped")
    assert {key: point.value for key, point in points.items()} == {
        (("operation", "none"), ("reason", "out_of_scope")): 1
    }


@pytest.mark.asyncio
async def test_key_id_is_the_only_access_attribute_on_the_span(
    telemetry: RuntimeAccessTelemetry, tracer: trace.Tracer, spans: InMemorySpanExporter
) -> None:
    """The request span learns the key ID and nothing else about the caller's access.

    Mutant killed: the tenant, project or grants added to the span, which puts what a
    caller may read into every trace.
    """
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS)
    service = AccessService(store, AccessServiceOptions(environment="dev"))
    raw_key = raw_keys["hr.user"]

    with tracer.start_as_current_span("request"):
        async with access_decision(telemetry, transport=Transport.HTTP, operation="search"):
            access = await service.context_for_key(raw_key)
            await service.check_request(access, AccessRequest(Action.SEARCH))

    (span,) = spans.get_finished_spans()
    attributes = dict(span.attributes or {})
    access_attributes = {
        key: value for key, value in attributes.items() if key.startswith("harborrag.access.")
    }
    assert access_attributes == {KEY_ID_ATTRIBUTE: store.key_id("hr.user")}
    assert not any(raw_key in str(value) for value in attributes.values())


def test_unavailable_decisions_log_at_warning(
    telemetry: RuntimeAccessTelemetry, decision_log: pytest.LogCaptureFixture
) -> None:
    """Only an access engine that could not answer logs above INFO."""
    for decision in (
        AccessDecision.ALLOWED,
        AccessDecision.NOT_FOUND,
        AccessDecision.UNAVAILABLE,
    ):
        telemetry.record_decision(_record(decision=decision))

    levels = {event.decision_code: event.levelno for event in _decision_events(decision_log)}
    assert levels == {
        "allowed": logging.INFO,
        "not_found": logging.INFO,
        "unavailable": logging.WARNING,
    }


@pytest.mark.parametrize(
    ("dropped", "expected_count", "expected_reason"),
    [
        ({}, 0, ""),
        (
            dict.fromkeys(DropReason, 1),
            4,
            "malformed:1,not_active:1,out_of_scope:1,unknown_document:1",
        ),
    ],
)
def test_dropped_reasons_are_sorted_reason_count_pairs(
    telemetry: RuntimeAccessTelemetry,
    decision_log: pytest.LogCaptureFixture,
    dropped: dict[DropReason, int],
    expected_count: int,
    expected_reason: str,
) -> None:
    """No drop logs an empty reason, and every reason renders as a sorted pair."""
    telemetry.record_decision(_record(dropped=dropped))

    (event,) = _decision_events(decision_log)
    assert (event.dropped_count, event.dropped_reason) == (expected_count, expected_reason)
