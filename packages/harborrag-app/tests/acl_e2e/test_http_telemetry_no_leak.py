"""No log record or trace span of the HTTP surface holds document text, a raw key or a secret.

Every corpus key searches with a query that holds no canary token, reads a passage by ID,
and is refused on an admin route; the tenant admin also makes and removes a group, and no
key and a bad key are refused. Every record the ``harborrag`` logger passes at DEBUG, and
every span the HTTP server opens, is then searched for each canary token, each raw key and
each key's secret part. Chat stays out, because a conversation stores its answer text.
In process only: on a stack the logs and traces live in Loki and Langfuse. Each security
test names the mutant it kills.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Iterator, Mapping

import pytest
from e2e_in_process import in_process_stores
from e2e_target import KEY_NAMES, MATRIX_QUERY, SCOPE_PICKS, Column, E2eTarget, content_tokens
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from harborrag_core.security.canary_corpus import CBTW
from harborrag_runtime.observability import http_tracing

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.acl,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.xdist_group("acl_postgres"),
]

ROOT_LOGGER = "harborrag"
"""The logger the log exporter is attached to."""
STANDARD_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}
"""Fields every log record has; any other field came from ``extra``."""


class _Kept(logging.Handler):
    """Keep every record the logger passes, as the exporter receives it."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the record."""
        self.records.append(record)


class _TestTracerLookup:
    """Answer the tracer lookup ``http_tracing`` makes on each request from the test provider.

    Args:
        provider: The test's tracer provider.
    """

    def __init__(self, provider: TracerProvider) -> None:
        self._provider = provider

    def get_tracer(self, name: str) -> trace.Tracer:
        """Return the test provider's tracer called ``name``."""
        return self._provider.get_tracer(name)


@pytest.fixture
def harborrag_records() -> Iterator[list[logging.LogRecord]]:
    """Capture every record of the ``harborrag`` logger tree at DEBUG, for this test."""
    logger = logging.getLogger(ROOT_LOGGER)
    level = logger.level
    kept = _Kept()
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
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(http_tracing, "trace", _TestTracerLookup(provider))
        yield spans


def _record_texts(record: logging.LogRecord) -> list[str]:
    """Return a record's message, its arguments and every value it got from ``extra``."""
    extras = [
        value for name, value in record.__dict__.items() if name not in STANDARD_RECORD_FIELDS
    ]
    arguments = record.args if isinstance(record.args, tuple) else (record.args,)
    return [record.getMessage(), *map(str, arguments), *map(str, extras)]


def _span_texts(span: ReadableSpan) -> list[str]:
    """Return a span's name, attribute values and every event's name and attribute values."""
    texts = [span.name, *map(str, (span.attributes or {}).values())]
    for event in span.events:
        texts.extend([event.name, *map(str, (event.attributes or {}).values())])
    return texts


def _found_in(texts: list[str], secrets_by_name: Mapping[str, str]) -> list[str]:
    """Name every canary token and every secret that appears in ``texts``."""
    joined = "\n".join(texts)
    named = sorted(content_tokens(joined))
    named.extend(name for name, value in secrets_by_name.items() if value in joined)
    return named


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
        await client.post("/v1/search", json={"query": MATRIX_QUERY, "top_k": 50})
        await client.get(f"/v1/evidence/{evidence}")
        await client.get("/v1/admin/users")
    admin = target.client(CBTW)
    created = await admin.post(
        "/v1/admin/groups", json={"name": f"Telemetry-{secrets.token_hex(4)}"}
    )
    assert created.status_code == 201, created.status_code
    removed = await admin.delete(f"/v1/admin/groups/{created.json()['group_id']}")
    assert removed.status_code == 204, removed.status_code
    await target.client(None).get("/v1/me")
    await target.column_client(Column.BAD_KEY).get("/v1/me")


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
    assert spans, "no span was captured"
    in_records = {
        found
        for record in harborrag_records
        for found in _found_in(_record_texts(record), secrets_by_name)
    }
    in_spans = {found for span in spans for found in _found_in(_span_texts(span), secrets_by_name)}
    assert (in_records, in_spans) == (set(), set())
