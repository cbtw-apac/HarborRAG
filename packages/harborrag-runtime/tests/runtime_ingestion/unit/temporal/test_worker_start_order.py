"""The worker reads its settings before it installs telemetry: the real ``main`` in a process.

Telemetry providers are process-wide and are installed once, so each start runs in an
interpreter of its own. The OTLP endpoint is a local port nobody listens on.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

START = """
import opentelemetry.trace as trace
from pydantic import ValidationError
from temporalio.runtime import Runtime, TelemetryConfig

from harborrag_runtime.temporal import worker


async def run_workers(settings, *, stop_event):
    print("workers started")


worker.run_workers = run_workers
try:
    worker.main()
except ValidationError:
    print("settings refused")
print("tracer provider:", type(trace.get_tracer_provider()).__name__)
try:
    Runtime.set_default(Runtime(telemetry=TelemetryConfig()), error_if_already_set=True)
except RuntimeError:
    print("Temporal runtime: exporting")
else:
    print("Temporal runtime: untouched")
"""
"""Runs ``main`` with no Temporal connection, then prints what the start left behind."""


def _start_worker(directory: Path, **settings: str) -> subprocess.CompletedProcess[str]:
    """Start the worker with only the given settings and an OTLP endpoint.

    Args:
        directory: Working directory of the process, which holds no configuration.
        **settings: ``HARBORRAG_*`` variables of the process.

    Returns:
        The finished process and its output.
    """
    inherited = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("HARBORRAG_", "OTEL_"))
    }
    endpoint = {
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9",
        "OTEL_EXPORTER_OTLP_TIMEOUT": "1",
    }
    return subprocess.run(  # noqa: S603 - the test's own interpreter and script
        [sys.executable, "-c", START],
        cwd=directory,
        env={**inherited, **endpoint, **settings},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_a_worker_that_refuses_its_settings_installs_no_exporter(tmp_path: Path) -> None:
    """A refused setting ends the start before any telemetry is installed.

    Kills the mutant that installs the exporters first: the refused worker then starts
    exporter threads and the Temporal SDK's own runtime, which its exit has to wait for.
    """
    refused = _start_worker(tmp_path, HARBORRAG_TEMPORAL_MAX_CONCURRENT_ACTIVITIES="0")

    assert refused.returncode == 0, refused.stderr
    assert refused.stdout.splitlines() == [
        "settings refused",
        "tracer provider: ProxyTracerProvider",
        "Temporal runtime: untouched",
    ]


def test_a_worker_with_valid_settings_exports_and_logs_their_warnings(tmp_path: Path) -> None:
    """A valid start installs both exporters, and a settings warning is a normal log line.

    Kills the mutants that never install an exporter, or that read the settings before
    logging is configured: the warning about a removed variable then has no time, level
    or logger name.
    """
    started = _start_worker(tmp_path, HARBORRAG_QDRANT_COLLECTION_PREFIX="canary")

    assert started.returncode == 0, started.stderr
    (warning,) = [
        line for line in started.stderr.splitlines() if "config.removed_setting_ignored" in line
    ]
    assert " WARNING  harborrag.runtime.config " in warning
    assert "canary" not in started.stderr
    assert started.stdout.splitlines() == [
        "workers started",
        "tracer provider: TracerProvider",
        "Temporal runtime: exporting",
    ]
