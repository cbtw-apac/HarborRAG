"""No log record or trace span of the HTTP surface holds document text, a raw key or a secret.

Every corpus key searches with a query that holds no canary token, reads a passage by ID,
and calls an admin route; the tenant admin also makes and removes a group, and no
key and a bad key are refused. Every record the ``harborrag`` logger passes at DEBUG, and
every span the HTTP server opens, is then searched for corpus text, each raw key and
each key's secret part. Chat stays out, because a conversation stores its answer text.
In process only: on a stack the logs and traces live in Loki and Langfuse. Each security
test names the mutant it kills.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Iterator
from contextlib import AsyncExitStack

import pytest
from e2e_admin import created, track_creation
from e2e_checks import record_texts, span_texts, telemetry_leaks
from e2e_in_process import in_process_stores
from e2e_target import KEY_NAMES, MATRIX_QUERY, SCOPE_PICKS, Column, E2eTarget
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from harborrag_core.security.canary_corpus import TENANT_A
from harborrag_runtime.observability import http_tracing

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.acl,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.xdist_group("acl_postgres"),
]

ROOT_LOGGER = "harborrag"
"""The logger the log exporter is attached to."""


class CapturedRecords(logging.Handler):
    """Keep every record the logger passes, as the exporter receives it."""

    def __init__(self) -> None:
        """Capture records at DEBUG and above."""
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the record."""
        self.records.append(record)


class TracerLookup:
    """Answer the tracer lookup ``http_tracing`` makes on each request from the test provider.

    Args:
        provider: The test's tracer provider.
    """

    def __init__(self, provider: TracerProvider) -> None:
        """Use a test-local provider for HTTP spans."""
        self._provider = provider

    def get_tracer(self, name: str) -> trace.Tracer:
        """Return the test provider's tracer called ``name``."""
        return self._provider.get_tracer(name)


@pytest.fixture
def harborrag_records() -> Iterator[list[logging.LogRecord]]:
    """Capture every record of the ``harborrag`` logger tree at DEBUG, for this test."""
    logger = logging.getLogger(ROOT_LOGGER)
    level = logger.level
    kept = CapturedRecords()
    logger.setLevel(logging.DEBUG)
    logger.addHandler(kept)
    try:
        yield kept.records
    finally:
        logger.removeHandler(kept)
        logger.setLevel(level)


@pytest.fixture
def server_spans() -> Iterator[InMemorySpanExporter]:
    """Point the HTTP server spans at a test provider for this test, and yield what it ends."""
    spans = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(http_tracing, "trace", TracerLookup(provider))
            yield spans
    finally:
        provider.shutdown()


def _secrets(target: E2eTarget) -> dict[str, str]:
    """Return every raw key and secret part the target presents, by a name that holds none."""
    raw = {f"key of {name}": value for name, value in target.keys.items()}
    raw.update({f"admin key of {tenant}": value for tenant, value in target.admin_keys.items()})
    raw["the wrong-secret key"] = target.wrong_secret_key()
    parts = {f"secret of the {name}": value.partition(".")[2] for name, value in raw.items()}
    return {**raw, **parts}


async def _exercise(target: E2eTarget) -> None:
    """Search, read by ID and be refused as every key, and write as the tenant admin."""
    for key_name in KEY_NAMES:
        client = target.client(key_name)
        evidence = target.references.evidence_ids[SCOPE_PICKS[Column(key_name)].source]
        search = await client.post("/v1/search", json={"query": MATRIX_QUERY, "top_k": 50})
        assert search.status_code == 200
        read = await client.get(f"/v1/evidence/{evidence}")
        assert read.status_code == (404 if key_name == Column.NO_GROUP else 200)
        users = await client.get("/v1/admin/users")
        expected = {Column.ADMIN: 200, Column.NO_GROUP: 404}
        assert users.status_code == expected.get(Column(key_name), 403)
    admin = target.client(TENANT_A)
    async with AsyncExitStack() as undo:
        name = f"Telemetry-{secrets.token_hex(4)}"
        await track_creation(undo, admin, "groups", "group_id", name=name)
        created(await admin.post("/v1/admin/groups", json={"name": name}), "group_id")
    for column in (Column.NO_KEY, Column.BAD_KEY):
        assert (await target.column_client(column).get("/v1/me")).status_code == 401


async def test_bypass_restricted_text_absent_from_logs_and_traces(
    target: E2eTarget,
    harborrag_records: list[logging.LogRecord],
    server_spans: InMemorySpanExporter,
) -> None:
    """No record or span holds a canary token, a raw key or a key's secret part.

    The records include each access decision. The spans are the HTTP server spans, one
    per request.

    Mutant killed: a debug log of the search's result text.
    """
    in_process_stores(target)

    await _exercise(target)

    secrets_by_name = _secrets(target)
    spans = server_spans.get_finished_spans()
    assert harborrag_records, "no record was captured"
    # Each key makes three requests. Group cleanup adds two list calls to the
    # create and delete, and the two invalid credentials each make one request.
    assert len(spans) == 3 * len(KEY_NAMES) + 6, "expected one server span per request"
    in_records = {
        found
        for record in harborrag_records
        for found in telemetry_leaks(record_texts(record), secrets_by_name)
    }
    in_spans = {
        found for span in spans for found in telemetry_leaks(span_texts(span), secrets_by_name)
    }
    assert (in_records, in_spans) == (set(), set())
