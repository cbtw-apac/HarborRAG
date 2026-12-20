"""Temporal ingestion observability behavior."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace, TracebackType
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, Mock

import pytest
from prometheus_client import CollectorRegistry, generate_latest
from temporalio.exceptions import ApplicationError

from harborrag_core.contracts.errors import LabelGap, SourceLabelsInvalidError
from harborrag_core.ingestion import SourceAdmissionDecision
from harborrag_core.invariants import HarborInvariantError
from harborrag_engine.ingestion.chunking.schemas import ChunkingStatistics
from harborrag_engine.ingestion.release.models import DocumentReleaseOutcome
from harborrag_engine.ingestion.release.stage_models import RawCaptureStageResult
from harborrag_engine.ingestion.source.models import PlannedDocumentRelease
from harborrag_engine.security import NO_OPERATION, DropReason
from harborrag_runtime.ingestion.observability import (
    ArtifactMetricKind,
    ChunkMetricKind,
    DocumentMetricOutcome,
    IngestionStage,
    IngestionTelemetry,
)
from harborrag_runtime.ingestion.source.documents import SourceDocumentService
from harborrag_runtime.observability.observability_types import ScheduleState
from harborrag_runtime.observability.stage_observation import StageObservation
from harborrag_runtime.temporal.activity_observability import (
    ActivityObservability,
)
from harborrag_runtime.temporal.failure_handling import durable_failure
from harborrag_runtime.temporal.ingestion_activities import IngestionActivities
from harborrag_runtime.temporal.schemas import (
    DocumentFailureInput,
    DocumentIngestionInput,
    PreparedDocument,
    WorkflowArtifactReference,
)
from runtime_ingestion.fixtures.release import release_request

pytestmark = pytest.mark.unit

RUNNING_SCHEDULE = ScheduleState(paused=False, expected_paused=False, skipped_overlap=0)


class RecordingSpan:
    """Span double that keeps its attributes, events and status."""

    def __init__(self) -> None:
        self.attributes: dict[str, object] = {}
        self.events: list[tuple[str, dict[str, object]]] = []
        self.status: object | None = None

    def set_attribute(self, key: str, value: object) -> None:
        """Keep the attribute."""
        self.attributes[key] = value

    def add_event(self, name: str, attributes: dict[str, object]) -> None:
        """Keep the event."""
        self.events.append((name, attributes))

    def set_status(self, status: object) -> None:
        """Keep the status."""
        self.status = status


class RecordingSpanContext:
    """Span context manager double that records the exception type it exits with.

    Args:
        span: The span it enters.
    """

    def __init__(self, span: RecordingSpan) -> None:
        self.span = span
        self.exception_type: type[BaseException] | None = None

    def __enter__(self) -> RecordingSpan:
        """Return the span."""
        return self.span

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        _exception: BaseException | None,
        _traceback: TracebackType | None,
    ) -> Literal[False]:
        """Record the exception type and let any exception through."""
        self.exception_type = exception_type
        return False


class RecordingTracer:
    """Tracer double that records every span name and option it is asked for."""

    def __init__(self) -> None:
        self.names: list[str] = []
        self.options: list[dict[str, object]] = []
        self.contexts: list[RecordingSpanContext] = []

    def start_as_current_span(self, name: str, **options: object) -> RecordingSpanContext:
        """Record the span request and return a fresh recording span context."""
        self.names.append(name)
        self.options.append(options)
        context = RecordingSpanContext(RecordingSpan())
        self.contexts.append(context)
        return context


def test_stage_observation_records_span_duration_outcome_and_retry() -> None:
    """A stage records its span, outcome, attempt and a retry counter."""
    tracer = RecordingTracer()
    telemetry = IngestionTelemetry(
        registry=CollectorRegistry(),
        tracer=tracer,
    )

    with telemetry.stage(
        IngestionStage.CHUNK,
        attempt=2,
        attributes={"harborrag.connector.type": "local"},
    ):
        pass

    output = generate_latest(telemetry.registry).decode()
    span = tracer.contexts[0].span
    assert tracer.names == ["harborrag.ingestion.chunk"]
    assert span.attributes["harborrag.ingestion.stage"] == "chunk"
    assert span.attributes["harborrag.ingestion.outcome"] == "succeeded"
    assert span.attributes["temporal.activity.attempt"] == 2
    assert 'stage="chunk"' in output
    assert 'outcome="succeeded"' in output
    assert "harborrag_ingestion_temporal_activity_retries_total" in output


def test_schedule_metrics_record_runs_latency_and_pause_state() -> None:
    """Scheduled runs, their start latency and the pause state are exported per schedule."""
    telemetry = IngestionTelemetry(registry=CollectorRegistry())
    telemetry.record_scheduled_run("daily-sync", "started", schedule_to_start_seconds=2.5)
    telemetry.record_scheduled_run("daily-sync", "failed")
    telemetry.record_schedule_states(
        {"daily-sync": ScheduleState(paused=True, expected_paused=False, skipped_overlap=3)}
    )

    output = generate_latest(telemetry.registry).decode()

    assert (
        'harborrag_temporal_scheduled_runs_total{outcome="started",schedule_id="daily-sync"} 1.0'
        in output
    )
    assert (
        'harborrag_temporal_scheduled_runs_total{outcome="failed",schedule_id="daily-sync"} 1.0'
        in output
    )
    assert 'harborrag_temporal_schedule_paused{schedule_id="daily-sync"} 1.0' in output
    assert 'harborrag_temporal_schedule_expected_paused{schedule_id="daily-sync"} 0.0' in output
    assert (
        'harborrag_temporal_schedule_actions_skipped_overlap{schedule_id="daily-sync"} 3.0'
        in output
    )
    assert (
        'harborrag_temporal_schedule_to_start_seconds_count{schedule_id="daily-sync"} 1.0' in output
    )


def test_stage_observation_preserves_failures_and_marks_span() -> None:
    """A failing stage re-raises, marks its span failed and keeps the message off the span."""
    tracer = RecordingTracer()
    telemetry = IngestionTelemetry(
        registry=CollectorRegistry(),
        tracer=tracer,
    )

    with pytest.raises(RuntimeError, match="source failure"):
        with telemetry.stage(IngestionStage.VERIFICATION):
            raise RuntimeError("source failure")

    output = generate_latest(telemetry.registry).decode()
    span = tracer.contexts[0].span
    assert tracer.contexts[0].exception_type is RuntimeError
    assert tracer.options[0] == {"record_exception": False, "set_status_on_exception": False}
    assert span.attributes["harborrag.ingestion.outcome"] == "failed"
    assert span.attributes["error.type"] == "RuntimeError"
    assert span.events == [("exception", {"exception.type": "builtins.RuntimeError"})]
    assert "source failure" not in repr(span.status)
    assert 'outcome="failed"' in output


class _FailingSpan:
    def set_attribute(self, key: str, value: object) -> None:
        raise RuntimeError("set_attribute boom")


class _FailingSpanContext:
    def __enter__(self) -> _FailingSpan:
        return _FailingSpan()

    def __exit__(
        self,
        _exception_type: type[BaseException] | None,
        _exception: BaseException | None,
        _traceback: TracebackType | None,
    ) -> Literal[False]:
        raise RuntimeError("end_span boom")


class _FailingTracer:
    def start_as_current_span(self, _name: str, **_options: object) -> _FailingSpanContext:
        return _FailingSpanContext()


class _FailingTelemetry:
    """Telemetry double whose every hook raises, to prove failure isolation."""

    def __init__(self, *, fail_start_span: bool = True) -> None:
        self._fail_start_span = fail_start_span

    def record_activity_retry(self, stage: IngestionStage) -> None:
        raise RuntimeError("record_activity_retry boom")

    def record_stage(self, stage: IngestionStage, outcome: str, duration: float) -> None:
        raise RuntimeError("record_metrics boom")

    def stage_tracer(self) -> _FailingTracer:
        if self._fail_start_span:
            raise RuntimeError("start_span boom")
        return _FailingTracer()


def test_stage_observation_isolates_start_span_and_retry_failures() -> None:
    """A tracer or retry counter that raises on start never fails the stage."""
    observation = StageObservation(
        telemetry=cast(Any, _FailingTelemetry(fail_start_span=True)),
        stage=IngestionStage.CHUNK,
        attempt=2,
        attributes={},
    )

    entered = observation.__enter__()
    assert entered is observation

    assert observation.__exit__(None, None, None) is False


def test_stage_observation_isolates_span_and_metric_failures() -> None:
    """A span or metric hook that raises on exit never fails the stage."""
    observation = StageObservation(
        telemetry=cast(Any, _FailingTelemetry(fail_start_span=False)),
        stage=IngestionStage.CHUNK,
        attempt=1,
        attributes={},
    )

    observation.__enter__()

    assert observation.__exit__(None, None, None) is False


def test_domain_counters_use_bounded_labels_and_never_record_zeroes() -> None:
    """Unknown connector types collapse to ``other`` and zero amounts record nothing.

    Final-check drops go to the access telemetry, so the retired stale counter is absent.
    """
    telemetry = IngestionTelemetry(registry=CollectorRegistry())

    telemetry.record_documents(DocumentMetricOutcome.DISCOVERED, "local", 2)
    telemetry.record_documents(DocumentMetricOutcome.FAILED, "custom-provider")
    telemetry.record_documents(DocumentMetricOutcome.ADMITTED, "github_repository")
    telemetry.record_artifact_bytes(ArtifactMetricKind.RAW, 512)
    telemetry.record_artifact_bytes(ArtifactMetricKind.CANONICAL, 0)
    telemetry.record_chunks(ChunkMetricKind.ROUTE, 1)
    telemetry.record_chunk_tokens(64)
    telemetry.record_rate_limit_wait("jira", 0.25)
    telemetry.record_discovery_page(
        "custom-provider",
        root_count=25,
        duration_seconds=1.5,
        replayed=False,
    )
    telemetry.record_discovery_page(
        "custom-provider",
        root_count=25,
        duration_seconds=0,
        replayed=True,
    )
    telemetry.record_temporal_worker_slots("harborrag-discovery", 6)
    telemetry.record_temporal_queue_depth("harborrag-discovery", 12)
    telemetry.record_temporal_worker_slot_saturation(
        "harborrag-discovery",
        slots=6,
        depth=12,
    )
    telemetry.record_cleanup_backlog(3)
    telemetry.record_final_check_drops({DropReason.NOT_ACTIVE: 2, DropReason.OUT_OF_SCOPE: 3})

    output = generate_latest(telemetry.registry).decode()
    assert 'connector_type="local",outcome="discovered"' in output
    assert 'connector_type="other",outcome="failed"' in output
    assert 'connector_type="github",outcome="admitted"' in output
    assert 'kind="raw"' in output
    assert 'kind="canonical"' not in output
    assert "harborrag_ingestion_chunk_tokens_total 64.0" in output
    assert 'connector_type="jira"' in output
    assert 'connector_type="other",outcome="fetched"' in output
    assert 'connector_type="other",outcome="replayed"' in output
    assert "harborrag_ingestion_discovery_page_duration_seconds_sum" in output
    assert 'harborrag_temporal_task_queue_depth{task_queue="harborrag-discovery"} 12.0' in output
    assert 'harborrag_temporal_worker_slots{task_queue="harborrag-discovery"} 6.0' in output
    assert (
        'harborrag_temporal_worker_slot_saturation{task_queue="harborrag-discovery"} 1.0' in output
    )
    assert "harborrag_ingestion_cleanup_backlog 3.0" in output
    assert "harborrag_retrieval_stale_candidates_rejected_total" not in output


@pytest.mark.acl
def test_out_of_scope_drops_are_counted_and_warned_about(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A point whose labels drifted from PostgreSQL is dropped loudly, by count only.

    Mutants killed: ``OUT_OF_SCOPE`` left out of the metric, or dropped with no warning, so
    nobody learns the projection drifted; and a warning for any other reason.
    """
    telemetry = IngestionTelemetry(registry=CollectorRegistry())

    def counted(reason: DropReason) -> float:
        labels = {"reason": reason.value, "operation": NO_OPERATION}
        name = "harborrag_access_final_check_dropped_total"
        return telemetry.registry.get_sample_value(name, labels) or 0.0

    before = {reason: counted(reason) for reason in DropReason}

    telemetry.record_final_check_drops({DropReason.NOT_ACTIVE: 2})
    quiet = [record for record in caplog.records if record.levelno >= logging.WARNING]
    telemetry.record_final_check_drops({DropReason.NOT_ACTIVE: 1, DropReason.OUT_OF_SCOPE: 3})

    added = {reason: counted(reason) - before[reason] for reason in DropReason}
    assert {reason: count for reason, count in added.items() if count} == {
        DropReason.NOT_ACTIVE: 3,
        DropReason.OUT_OF_SCOPE: 3,
    }
    assert quiet == []
    (warning,) = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert "retrieval.final_check_out_of_scope" in warning.getMessage()
    assert "3" in warning.getMessage()


def test_unchanged_document_records_one_terminal_skip_outcome() -> None:
    """An unchanged document is counted once, as skipped."""
    telemetry = Mock(spec=IngestionTelemetry)
    observability = ActivityObservability(telemetry)
    capture = RawCaptureStageResult(
        document_id="document:stable",
        document_version_id="document-version:active",
        decision=SourceAdmissionDecision.UNCHANGED,
    )

    observability.record_capture(capture, "local")
    observability.record_publication(
        DocumentReleaseOutcome(
            document_id=capture.document_id,
            document_version_id=capture.document_version_id,
            decision=capture.decision,
        ),
        "local",
    )

    telemetry.record_documents.assert_called_once_with(
        DocumentMetricOutcome.SKIPPED,
        "local",
    )


def test_activity_observability_translates_successful_stage_results() -> None:
    """Each stage result becomes its document, artifact and token metrics."""
    telemetry = Mock(spec=IngestionTelemetry)
    observability = ActivityObservability(telemetry)
    raw_reference = SimpleNamespace(source_artifact=SimpleNamespace(byte_size=512))
    capture = SimpleNamespace(unchanged=False, raw_reference=raw_reference)
    prepared = SimpleNamespace(canonical_reference=SimpleNamespace(byte_size=256))
    statistics = ChunkingStatistics(
        route_chunk_count=2,
        evidence_chunk_count=3,
        table_chunk_count=1,
        rejected_chunk_count=1,
        total_token_count=42,
    )

    observability.record_discovery("jira", 3, replayed=False)
    observability.record_discovery("jira", 2, replayed=True)
    observability.record_discovery_page(
        "jira",
        root_count=3,
        duration_seconds=0.25,
        replayed=False,
    )
    observability.record_capture(cast(Any, capture), "jira")
    observability.record_prepared(cast(Any, prepared))
    observability.record_prepared(cast(Any, SimpleNamespace(canonical_reference=None)))
    observability.record_chunking(None)
    observability.record_chunking(statistics)
    observability.record_publication(cast(Any, SimpleNamespace(published=True)), "jira")
    observability.record_document_failure("jira")

    telemetry.record_documents.assert_any_call(DocumentMetricOutcome.DISCOVERED, "jira", 3)
    telemetry.record_documents.assert_any_call(DocumentMetricOutcome.REPLAYED, "jira", 2)
    telemetry.record_documents.assert_any_call(DocumentMetricOutcome.ADMITTED, "jira")
    telemetry.record_documents.assert_any_call(DocumentMetricOutcome.ACTIVATED, "jira")
    telemetry.record_documents.assert_any_call(DocumentMetricOutcome.FAILED, "jira")
    telemetry.record_artifact_bytes.assert_any_call(ArtifactMetricKind.RAW, 512)
    telemetry.record_artifact_bytes.assert_any_call(ArtifactMetricKind.CANONICAL, 256)
    telemetry.record_chunk_tokens.assert_called_once_with(42)


def test_capture_without_a_raw_reference_fails_the_stage_invariant() -> None:
    """A changed capture without a raw reference breaks the stage invariant."""
    observability = ActivityObservability(Mock(spec=IngestionTelemetry))
    capture = SimpleNamespace(unchanged=False, raw_reference=None)

    with pytest.raises(HarborInvariantError, match="raw_reference must not be None"):
        observability.record_capture(cast(Any, capture), "jira")


def test_application_error_is_preserved_and_verification_failure_is_counted() -> None:
    """An ApplicationError passes the boundary unchanged and counts a verification failure."""
    telemetry = IngestionTelemetry(registry=CollectorRegistry())
    observability = ActivityObservability(telemetry)
    error = ApplicationError("safe failure", type="verification_failed", non_retryable=True)

    with pytest.raises(ApplicationError) as raised:
        with observability.boundary("VerifyProjections"):
            raise error

    assert raised.value is error
    output = generate_latest(telemetry.registry).decode()
    assert "harborrag_ingestion_projection_verification_failures_total 1.0" in output


def test_an_activity_failure_line_keeps_every_field_and_no_error_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A field with an unsafe name is dropped silently, so the failure line is checked whole."""
    observability = ActivityObservability(IngestionTelemetry(registry=CollectorRegistry()))
    caplog.set_level(logging.DEBUG)

    with pytest.raises(Exception), observability.boundary("VerifyProjections"):
        raise ConnectionError("store down at db.internal.example:5432")

    (record,) = [
        item for item in caplog.records if item.__dict__.get("event") == "ingestion.activity_failed"
    ]
    assert "dropped_fields" not in record.__dict__
    assert record.__dict__["error_type"] == "ConnectionError"
    assert record.__dict__["category_kind"]
    assert record.__dict__["error_code"]
    assert "db.internal.example" not in record.getMessage()


@pytest.mark.acl
@pytest.mark.asyncio
async def test_label_errors_leave_activities_non_retryable_with_their_code() -> None:
    """A label error fails the publish activity for good, and the inbox shows its code.

    The publication gate's error crosses the real activity boundary, then the workflow's
    failure recording runs with the type it reads from the activity error.

    Mutants killed: ``SourceLabelsInvalidError`` left out of the failure table, so the
    activity is retried with a generic code; the inbox code recorded without the
    ``document_release_`` prefix the failure inbox reads.
    """
    recorded = AsyncMock()
    planned = PlannedDocumentRelease(
        request=release_request(source_version="1"), document_id="document-1"
    )
    runtime = SimpleNamespace(
        stages=SimpleNamespace(
            projections=SimpleNamespace(
                publish_version=AsyncMock(
                    side_effect=SourceLabelsInvalidError(LabelGap.CHUNK_UNLABELLED)
                )
            ),
            preparation=SimpleNamespace(record_failure=AsyncMock()),
        ),
        sources=SourceDocumentService(
            control=cast(
                Any, SimpleNamespace(tasks=SimpleNamespace(record_document_result=recorded))
            ),
            documents=cast(Any, object()),
        ),
        source_plans=None,
    )
    activities = IngestionActivities(
        cast(Any, runtime), telemetry=IngestionTelemetry(registry=CollectorRegistry())
    )
    activities._documents = cast(Any, SimpleNamespace(get=AsyncMock(return_value=planned)))
    document = DocumentIngestionInput(
        "task-1",
        "default",
        "local-docs",
        WorkflowArtifactReference(
            bucket="artifacts",
            key="plans/task.json",
            sha256="a" * 64,
            byte_size=10,
            media_type="application/json",
        ),
        0,
    )
    prepared = PreparedDocument(
        document, "document-1", "version-1", SourceAdmissionDecision.NEW.value
    )

    with pytest.raises(ApplicationError) as raised:
        await activities.publish_version(prepared)
    error_type, _ = durable_failure(raised.value)
    await activities.record_document_failure(
        DocumentFailureInput(document, prepared, "PublishVersion", error_type)
    )

    result = recorded.await_args.args[0].result
    assert raised.value.type == "source_labels_invalid"
    assert raised.value.non_retryable is True
    assert result["safe_error_code"] == "document_release_source_labels_invalid"
    assert result["failure_stage"] == "PublishVersion"


def test_schedule_states_seed_outcome_series_so_the_first_failure_alerts() -> None:
    """A known schedule exports a zero failed series before its first run."""
    telemetry = IngestionTelemetry(registry=CollectorRegistry())
    telemetry.record_schedule_states({"daily-sync": RUNNING_SCHEDULE})

    output = generate_latest(telemetry.registry).decode()

    assert (
        'harborrag_temporal_scheduled_runs_total{outcome="failed",schedule_id="daily-sync"} 0.0'
        in output
    )


def test_the_longest_gap_is_reported_while_it_is_known() -> None:
    """The stale-schedule rule picks each schedule's window from this gauge.

    Kills the mutants: an unknown gap reported as 0, which makes every schedule look
    daily; and a gap kept after its schedule is gone or has no more runs.
    """
    telemetry = IngestionTelemetry(registry=CollectorRegistry())
    series = "harborrag_temporal_schedule_longest_gap_seconds{"
    weekly = replace(RUNNING_SCHEDULE, longest_gap=timedelta(days=7))

    telemetry.record_schedule_states({"weekly": weekly, "ending": weekly, "once": RUNNING_SCHEDULE})
    first = generate_latest(telemetry.registry).decode()
    telemetry.record_schedule_states({"ending": RUNNING_SCHEDULE})
    second = generate_latest(telemetry.registry).decode()

    assert f'{series}schedule_id="weekly"}} 604800.0' in first
    assert f'{series}schedule_id="once"}}' not in first
    assert series not in second


def test_first_recorded_run_seeds_every_outcome_series() -> None:
    """The first recorded run also exports zero series for the other outcomes."""
    telemetry = IngestionTelemetry(registry=CollectorRegistry())
    telemetry.record_scheduled_run("daily-sync", "started")

    output = generate_latest(telemetry.registry).decode()

    assert (
        'harborrag_temporal_scheduled_runs_total{outcome="failed",schedule_id="daily-sync"} 0.0'
        in output
    )
