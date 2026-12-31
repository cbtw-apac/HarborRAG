"""Temporal ingestion worker composition and lifecycle."""

from __future__ import annotations

import asyncio
import signal
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config.temporal import (
    TemporalConnectionConfig,
    TemporalRuntimeConfig,
    TemporalTLSConfig,
    WorkerConfig,
)
from harborrag_runtime.ingestion.observability import IngestionTelemetry
from harborrag_runtime.scheduling.models import (
    ScheduleDefinition,
    ScheduledWorkflow,
    ScheduleView,
    SourceScheduleTarget,
)
from harborrag_runtime.temporal import connection as connection_module
from harborrag_runtime.temporal import worker as worker_module
from harborrag_runtime.temporal_models import TaskQueueConfig

pytestmark = pytest.mark.unit

LEAKED_VALUE = "leak-7f3a"


class _Worker:
    def __init__(self, finish: asyncio.Event | None = None) -> None:
        self._finish = finish
        self.shutdown = AsyncMock(side_effect=self._shutdown)

    async def _shutdown(self) -> None:
        if self._finish is not None:
            self._finish.set()

    async def run(self) -> None:
        if self._finish is not None:
            await self._finish.wait()


@pytest.mark.asyncio
async def test_worker_composes_all_six_task_queues(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker builds one SDK worker per task queue, after connecting and starting."""
    lifecycle: list[str] = []
    runtime = SimpleNamespace(
        start=AsyncMock(side_effect=lambda: lifecycle.append("runtime-start")),
        close=AsyncMock(),
        telemetry=IngestionTelemetry(),
        source_plans=object(),
    )
    built: list[tuple[str, tuple[object, ...], tuple[object, ...]]] = []

    def build_worker(_client, _config, *, task_queue, workflows=(), activities=()):
        built.append((task_queue, tuple(workflows), tuple(activities)))
        return _Worker()

    wait = AsyncMock()
    monkeypatch.setattr(
        worker_module.TemporalRuntimeConfig,
        "from_settings",
        lambda _settings: TemporalRuntimeConfig(),
    )
    monkeypatch.setattr(
        worker_module,
        "build_ingestion_runtime",
        lambda _settings: runtime,
    )
    connect = AsyncMock(side_effect=lambda _config: lifecycle.append("temporal-connect"))
    monkeypatch.setattr(worker_module, "connect_temporal_client", connect)
    monkeypatch.setattr(worker_module, "_build_worker", build_worker)
    monkeypatch.setattr(worker_module, "_wait_for_shutdown", wait)

    stop = asyncio.Event()
    await worker_module.run_workers(SimpleNamespace(), stop_event=stop)

    assert tuple(item[0] for item in built) == (
        "harborrag-discovery",
        "harborrag-transform",
        "harborrag-io",
        "harborrag-parser",
        "harborrag-model",
        "harborrag-index",
    )
    index_activity_names = {activity.__name__ for activity in built[-1][2]}
    assert "repair_reindex_relations" in index_activity_names
    runtime.start.assert_awaited_once()
    runtime.close.assert_awaited_once()
    wait.assert_awaited_once()
    assert lifecycle[:2] == ["temporal-connect", "runtime-start"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("interval", "expected"), [(0.0, []), (45.0, [45.0])])
async def test_schedule_metrics_loop_follows_its_interval_setting(
    monkeypatch: pytest.MonkeyPatch, interval: float, expected: list[float]
) -> None:
    """The schedule metrics loop starts only for a positive interval, with that interval."""
    runtime = SimpleNamespace(
        start=AsyncMock(),
        close=AsyncMock(),
        telemetry=IngestionTelemetry(),
        source_plans=object(),
    )
    started: list[float] = []

    async def metrics_loop(_telemetry, _client, _config, _stop, *, interval):
        started.append(interval)

    async def wait_for_shutdown(*_args, **_kwargs):
        """Yield once so a started metrics task gets to run."""
        await asyncio.sleep(0)

    monkeypatch.setattr(
        worker_module.TemporalRuntimeConfig,
        "from_settings",
        lambda _settings: TemporalRuntimeConfig(),
    )
    monkeypatch.setattr(worker_module, "build_ingestion_runtime", lambda _settings: runtime)
    monkeypatch.setattr(worker_module, "connect_temporal_client", AsyncMock())
    monkeypatch.setattr(worker_module, "_build_worker", lambda *_args, **_kwargs: _Worker())
    monkeypatch.setattr(worker_module, "_wait_for_shutdown", wait_for_shutdown)
    monkeypatch.setattr(worker_module, "_schedule_metrics_loop", metrics_loop)

    await worker_module.run_workers(
        SimpleNamespace(schedule_metrics_interval_seconds=interval),
        stop_event=asyncio.Event(),
    )

    assert started == expected


@pytest.mark.asyncio
async def test_schedule_metrics_loop_reports_the_longest_gap_between_upcoming_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Friday, Monday and Tuesday night: the weekend is the gap that counts.

    Kills the mutants: the first or the shortest gap reported, which would call the
    weekend a missed run.
    """
    friday = datetime(2026, 12, 18, 2, tzinfo=UTC)
    view = ScheduleView(
        definition=ScheduleDefinition(
            schedule_id="weekdays",
            workflow=ScheduledWorkflow.SOURCE_INGESTION,
            cron="0 2 * * 1-5",
            target=SourceScheduleTarget(tenant_id="acme", connection_id="demo/tickets"),
        ),
        next_action_times=tuple(friday + timedelta(days=days) for days in (-1, 0, 3, 4)),
    )
    monkeypatch.setattr(
        worker_module.TemporalScheduleBackend, "list_all", AsyncMock(return_value=[view])
    )
    telemetry, stop = IngestionTelemetry(), asyncio.Event()
    stop.set()

    await worker_module._schedule_metrics_loop(telemetry, Mock(), TemporalRuntimeConfig(), stop)

    gap = telemetry.registry.get_sample_value(
        "harborrag_temporal_schedule_longest_gap_seconds", {"schedule_id": "weekdays"}
    )
    assert gap == timedelta(days=3).total_seconds()


@pytest.mark.asyncio
async def test_deployed_worker_attaches_enabled_summary_queue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An enabled summary policy attaches the summary queue for its tenants.

    A partial runtime still gets a summary factory, which cannot publish entity points.
    """
    policy = tmp_path / "graph-build.yaml"
    policy.write_text(
        "summarization:\n  enabled: true\ntenants:\n"
        "  - tenant_id: DEFAULT\n    sources:\n      - source_scope_id: docs\n",
        encoding="utf-8",
    )
    settings = RuntimeSettings(graph_build_config_path=policy)
    runtime = SimpleNamespace(control=object(), object_store=object())
    serve = AsyncMock()
    monkeypatch.setattr(worker_module, "serve_summaries", serve)
    stop = asyncio.Event()

    runner = worker_module._summary_runner(settings, runtime, object(), stop)

    assert runner is not None
    await runner
    assert serve.await_args.args[2] == ("DEFAULT",)
    assert serve.await_args.kwargs["stop_event"] is stop
    factory = serve.await_args.args[1]
    assert factory.vectors is None and factory.embed is None


@pytest.mark.asyncio
async def test_deployed_worker_lends_its_vector_and_embed_clients_to_summaries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Entity cards become searchable on the durable worker, not only on the CLI."""
    policy = tmp_path / "graph-build.yaml"
    policy.write_text(
        "summarization:\n  enabled: true\ntenants:\n"
        "  - tenant_id: DEFAULT\n    sources:\n      - source_scope_id: docs\n",
        encoding="utf-8",
    )
    settings = RuntimeSettings(graph_build_config_path=policy)
    vectors, embed_client = object(), object()
    runtime = SimpleNamespace(
        control=object(),
        object_store=object(),
        vector_repository=vectors,
        embed_client=embed_client,
    )
    serve = AsyncMock()
    monkeypatch.setattr(worker_module, "serve_summaries", serve)

    await worker_module._summary_runner(settings, runtime, object(), asyncio.Event())

    factory = serve.await_args.args[1]
    assert factory.vectors is vectors
    assert factory.embed is not None and factory.embed.client is embed_client


def test_worker_builds_sdk_worker_with_capacity_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK worker gets the task queue, identity, activity slots and shutdown grace."""
    constructor = Mock(return_value=object())
    monkeypatch.setattr(worker_module, "Worker", constructor)
    config = TemporalRuntimeConfig()
    workflow = type("Workflow", (), {})

    result = worker_module._build_worker(
        object(),
        config,
        task_queue="queue-1",
        workflows=(workflow,),
        activities=(lambda: None,),
    )

    assert result is constructor.return_value
    options = constructor.call_args.kwargs
    assert options["task_queue"] == "queue-1"
    assert options["identity"] == config.worker.identity
    assert options["max_concurrent_activities"] == config.worker.max_concurrent_activities
    assert (
        options["graceful_shutdown_timeout"].total_seconds()
        == config.worker.graceful_shutdown_seconds
    )


@pytest.mark.asyncio
async def test_emit_queue_metrics_records_depth_and_saturation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queue metrics record slots, depth and saturation for each of the six queues."""
    telemetry = Mock()
    monkeypatch.setattr(
        worker_module,
        "_describe_task_queue_depths",
        AsyncMock(return_value={"harborrag-discovery": 12, "harborrag-index": 0}),
    )
    config = TemporalRuntimeConfig(worker=WorkerConfig(max_concurrent_activities=4))

    await worker_module._emit_queue_metrics(telemetry, object(), config)

    assert telemetry.record_temporal_worker_slots.call_count == 6
    assert telemetry.record_temporal_queue_depth.call_count == 6
    assert telemetry.record_temporal_worker_slot_saturation.call_count == 6
    telemetry.record_temporal_worker_slots.assert_any_call("harborrag-discovery", 4)
    telemetry.record_temporal_queue_depth.assert_any_call("harborrag-discovery", 12)


@pytest.mark.asyncio
async def test_emit_queue_metrics_continues_when_depth_lookup_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queue whose depth lookup times out records no depth, and the others still do."""
    telemetry = Mock()

    class _WorkflowService:
        async def describe_task_queue(self, request):
            queue_name = request.task_queue.name
            if queue_name == "queue-timeout":
                await asyncio.Future()
            return SimpleNamespace(task_queue_status=SimpleNamespace(approximate_backlog_count=5))

    client = SimpleNamespace(service_client=SimpleNamespace(workflow_service=_WorkflowService()))
    config = TemporalRuntimeConfig(
        worker=WorkerConfig(max_concurrent_activities=4),
        task_queues=TaskQueueConfig(
            discovery="queue-timeout",
            transform="queue-ok",
            io="queue-io",
            parser="queue-parser",
            model="queue-model",
            index="queue-index",
        ),
    )

    monkeypatch.setattr(
        worker_module,
        "TASK_QUEUE_DEPTH_LOOKUP_TIMEOUT_SECONDS",
        0.01,
    )
    await worker_module._emit_queue_metrics(telemetry, client, config)

    telemetry.record_temporal_queue_depth.assert_any_call("queue-timeout", None)
    telemetry.record_temporal_queue_depth.assert_any_call("queue-ok", 5)
    telemetry.record_temporal_worker_slot_saturation.assert_any_call(
        "queue-timeout", slots=4, depth=None
    )


@pytest.mark.asyncio
async def test_worker_connects_plaintext_and_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Temporal client connects without TLS by default, and with the configured TLS."""
    connect = AsyncMock(return_value=object())
    monkeypatch.setattr(connection_module.Client, "connect", connect)

    await connection_module.connect_temporal_client(TemporalRuntimeConfig())
    assert connect.await_args.kwargs["tls"] is None

    secure = TemporalRuntimeConfig(
        connection=TemporalConnectionConfig(
            target="temporal.example:7233",
            tls=TemporalTLSConfig(
                enabled=True,
                domain="temporal.example",
                server_root_ca_cert=b"ca",
                client_cert=b"cert",
                client_private_key=b"key",
            ),
        )
    )
    await connection_module.connect_temporal_client(secure)
    tls = connect.await_args.kwargs["tls"]
    assert tls.domain == "temporal.example"
    assert tls.client_private_key == b"key"


@pytest.mark.asyncio
async def test_worker_waits_for_runs_without_a_stop_event() -> None:
    """Without a stop event the worker waits for its runs, then shuts every worker down."""
    workers = (_Worker(), _Worker())
    runs = asyncio.ensure_future(asyncio.sleep(0))

    await worker_module._wait_for_shutdown(
        workers,
        runs,
        stop_event=None,
    )

    assert all(worker.shutdown.await_count == 1 for worker in workers)


@pytest.mark.asyncio
async def test_worker_shutdown_unblocks_runs_after_stop() -> None:
    """A set stop event shuts the workers down, which lets their runs finish."""
    finish = asyncio.Event()
    workers = (_Worker(finish),)
    runs = asyncio.ensure_future(finish.wait())
    stop = asyncio.Event()
    stop.set()

    await worker_module._wait_for_shutdown(
        workers,
        runs,
        stop_event=stop,
    )

    assert workers[0].shutdown.await_count == 1
    assert runs.done()


@pytest.mark.asyncio
async def test_worker_shutdown_attempts_every_worker_before_raising() -> None:
    """A failed shutdown is raised only after every worker was asked to shut down."""
    finish = asyncio.Event()
    healthy = _Worker(finish)
    failing = _Worker(finish)

    async def fail_after_unblocking() -> None:
        finish.set()
        raise RuntimeError("shutdown failed")

    failing.shutdown.side_effect = fail_after_unblocking
    workers = (failing, healthy)
    runs = asyncio.gather(*(worker.run() for worker in workers))
    stop = asyncio.Event()
    stop.set()

    with pytest.raises(BaseExceptionGroup):
        await worker_module._wait_for_shutdown(workers, runs, stop_event=stop)

    assert all(worker.shutdown.await_count == 1 for worker in workers)


def test_worker_installs_only_supported_signal_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    """A signal the loop cannot handle is skipped, and only replaced handlers are kept."""
    installed: list[signal.Signals] = []

    class _Loop:
        def add_signal_handler(self, process_signal, _callback) -> None:
            if process_signal == signal.SIGTERM:
                raise NotImplementedError
            installed.append(process_signal)

    monkeypatch.setattr(worker_module.signal, "getsignal", lambda value: f"old-{value}")

    previous = worker_module._install_handlers(_Loop(), asyncio.Event())

    assert installed == [signal.SIGINT]
    assert set(previous) == {signal.SIGINT}


def test_thread_pool_covers_every_activity_slot_in_the_process() -> None:
    """The thread pool has one thread for each activity slot on all six queues.

    Loads, parses and chunking all block a thread. The default pool of cpu_count + 4
    would cap a replica well below its activity slots.
    """
    config = TemporalRuntimeConfig()

    assert worker_module.thread_pool_size(config) == 6 * config.worker.max_concurrent_activities


@pytest.mark.asyncio
async def test_worker_installs_the_sized_thread_pool_on_its_loop() -> None:
    """The worker installs a default executor of that size on its event loop."""
    config = TemporalRuntimeConfig()

    worker_module._size_thread_pool(config)

    executor = asyncio.get_running_loop()._default_executor
    assert executor is not None
    assert executor._max_workers == worker_module.thread_pool_size(config)


@pytest.mark.acl
@pytest.mark.parametrize(
    "name", ["HARBORRAG_CORPUS_ACCESS_MODE", "HARBORRAG_CORPUS_SHARED_TENANT_ID"]
)
def test_worker_start_refuses_a_removed_access_setting(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The worker's entry point refuses the variable before any worker runs, naming it.

    Kills: a worker that builds its own settings object without the start-up guard; a
    refusal that echoes the value.
    """
    started: list[RuntimeSettings] = []

    async def run_workers(settings: RuntimeSettings, *, stop_event: asyncio.Event) -> None:
        """Record a start instead of connecting to Temporal."""
        del stop_event
        started.append(settings)

    monkeypatch.setattr(worker_module, "configure_logging", lambda: None)
    monkeypatch.setattr(worker_module, "configure_telemetry_export", lambda service: False)
    monkeypatch.setattr(worker_module, "run_workers", run_workers)
    monkeypatch.setenv(name, LEAKED_VALUE)

    with pytest.raises(ValidationError) as raised:
        worker_module.main()

    assert name in str(raised.value)
    assert LEAKED_VALUE not in str(raised.value)
    assert started == []
