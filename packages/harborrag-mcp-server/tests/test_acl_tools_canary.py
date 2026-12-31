"""MCP reader tools over the canary world: nothing outside the grants reaches a caller.

The served registry runs the real retrieval engine and readers over a Qdrant loaded with the
canary corpus, embedded or a server. The corpus's permission store sits behind the key check,
the access check and the final check. A search stays inside the grants and narrows on
request. A read by ID of an item outside the grants answers and logs exactly as a missing one,
and a permission outage fails the call. ``list_sources`` lists only the granted sources, through
the real reader over the corpus catalog, and the document listing stays closed. Every key is
synthetic and lives in memory; a test never prints one.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace

import pytest
from acl_support import mcp_client, served_world
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from mcp.types import TextContent

from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    PROJECT_INTERNAL,
    TENANT_B,
    CanaryDocument,
    ExpectedAccess,
    canary_document_id,
    canary_project_id,
    canary_source_id,
    canary_source_scope_id,
)
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_runtime.observability.access_telemetry import DECISION_EVENT
from harborrag_runtime.testing.acl_world import (
    STALE_EMPLOYEES_TOKEN,
    CanarySearchWorld,
    canary_chunk_id,
)

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

SEARCH_TOOL = "vector_search"
EVIDENCE_TOOL = "fetch_evidence"
DOCUMENT_CONTEXT_TOOL = "get_document_context"
LIST_SOURCES_TOOL = "list_sources"
LIST_DOCUMENTS_TOOL = "list_documents"
UNKNOWN_TOOL = "no_such_tool"
HR_SOURCE_KEYS = ("employees", "recruiting")
"""The sources hr.user's grants reach, in the order ``list_sources`` lists them."""
CANARY_TOKEN = re.compile(r"CANARY(?:-[A-Z]+)+")
"""A canary token, such as ``CANARY-EMPLOYEES`` or ``CANARY-EMPLOYEES-SUPERSEDED``, matched whole."""
ALL_CANARIES = frozenset(source.canary for source in CANARY_CORPUS.sources)
EMPLOYEES_SOURCE = str(canary_source_id("employees"))
EMPLOYEES_CANARY = "CANARY-EMPLOYEES"
EMPLOYEES_DOCUMENT = {
    (document.source_key, document.name): document for document in CANARY_CORPUS.documents
}["employees", CANARY_DOCUMENT_NAME]
"""The EMPLOYEES canary document: every version before its active one is superseded."""
EMPLOYEES_SUPERSEDED_VERSION = 1
"""The first version of the EMPLOYEES canary document, superseded by the active one."""
EMPLOYEES_ACTIVE_VERSION = EMPLOYEES_DOCUMENT.superseded_versions + 1
EMPLOYEES_CHUNK_ID = canary_chunk_id(EMPLOYEES_DOCUMENT, EMPLOYEES_ACTIVE_VERSION)
EMPLOYEES_DOCUMENT_ID = str(canary_document_id(EMPLOYEES_DOCUMENT))
UNAVAILABLE_TEXT = "unavailable: permissions could not be read; retry later"
"""The whole error text of a call that met a permission outage."""
UNAVAILABLE_COMPLETION = {"complete": False, "reasons": ["unavailable"]}
"""The completion of a ``fetch_evidence`` call whose one item is unavailable."""
BLANK_VALUES: tuple[object, ...] = (None, [], {})
"""The values of a field an unavailable item leaves out."""
EMPLOYEES_TITLE = re.compile(rf"(?<!\w){re.escape(EMPLOYEES_DOCUMENT.name)}")
"""The EMPLOYEES canary's title as a value of its own; every canary ID embeds it after an underscore."""
TEXT_FRAGMENT_LENGTH = 16
"""How many characters of the EMPLOYEES canary's text in a row a log record must not repeat."""
EMPLOYEES_TEXT_FRAGMENTS = frozenset(
    EMPLOYEES_DOCUMENT.text[start : start + TEXT_FRAGMENT_LENGTH]
    for start in range(len(EMPLOYEES_DOCUMENT.text) - TEXT_FRAGMENT_LENGTH + 1)
)
"""Every stretch of ``TEXT_FRAGMENT_LENGTH`` characters of the EMPLOYEES canary's text."""
FASTMCP_LOGGER = "fastmcp"
"""FastMCP's logger, which keeps its records from the root logger."""
SERVER_LOGGERS = ("harborrag", "fastmcp.server", "mcp.server")
"""Prefixes of the loggers whose records a hidden and a missing read must share.

The others, such as ``httpx`` and the MCP client's, also log the test client's requests,
which carry a request counter.
"""
PLAIN_RECORD_FIELDS = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime"}
"""Fields every log record has; any other field is an extra the logging call added."""
AUDIT_VOLATILE_FIELDS = frozenset({"invocation_id", "timestamp", "arguments_sha256"})
"""Audit entry fields that change with every call or with its arguments."""
LOGGED_DURATION = re.compile(r'(duration_ms"?[=:]\s*)[0-9.]+')
"""A duration a log record carries, which changes with every call, such as the decision's."""


@dataclass(frozen=True)
class _Answer:
    """Everything an MCP client receives from one tool call.

    Attributes:
        texts: The text of each content block, in order.
        is_error: Whether the server marked the call as failed.
        structured: The structured result, or ``None`` when the call failed.
    """

    texts: tuple[str, ...]
    is_error: bool
    structured: dict[str, object] | None


@dataclass(frozen=True)
class _ObservedCall:
    """One tool call: the client's answer, its permission-store cost, its logs and its audit.

    Attributes:
        answer: Everything the client received.
        lookups: Permission-store document lookups the call made.
        records: Every log record written during the call, the server's and the client's.
        audit: The audit entries the call added, without ``AUDIT_VOLATILE_FIELDS``.
    """

    answer: _Answer
    lookups: int
    records: tuple[logging.LogRecord, ...]
    audit: tuple[dict[str, object], ...]


@dataclass(frozen=True)
class _Session:
    """An open MCP client session and the audit trail of the registry it calls.

    Attributes:
        client: The connected client.
        audit: The trail the served registry records every tool call in.
    """

    client: Client[StreamableHttpTransport]
    audit: McpAuditLog


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    """Capture every log record at DEBUG, FastMCP's own included.

    FastMCP's logger keeps its records from the root logger, so the capture handler is
    attached to it directly for the test.
    """
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger=FASTMCP_LOGGER)
    fastmcp_logger = logging.getLogger(FASTMCP_LOGGER)
    fastmcp_logger.addHandler(caplog.handler)
    yield caplog
    fastmcp_logger.removeHandler(caplog.handler)


def _expected(name: str) -> ExpectedAccess:
    """Return what the canary key ``name`` must and must not find."""
    return next(expected for expected in CANARY_CORPUS.expected if name == expected.key_name)


def _documents_of(*source_keys: str) -> set[str]:
    """Return the document ID of every corpus document in the given sources."""
    return {
        str(canary_document_id(document))
        for document in CANARY_CORPUS.documents
        if document.source_key in source_keys
    }


def _document_ids(result: Mapping[str, object]) -> set[str]:
    """Return the document ID of every passage of a ``vector_search`` result."""
    passages = result["results"]
    assert isinstance(passages, list)
    return {str(passage["metadata"]["document_id"]) for passage in passages}


def _tokens(result: Mapping[str, object]) -> set[str]:
    """Return every canary token in the serialized result, with each token's shorter prefixes.

    ``CANARY-EMPLOYEES-SUPERSEDED`` also counts as ``CANARY-EMPLOYEES``, so a ``never_find`` naming the
    EMPLOYEES canary catches a superseded EMPLOYEES passage.
    """
    tokens: set[str] = set()
    for token in CANARY_TOKEN.findall(json.dumps(result)):
        parts = token.split("-")
        tokens.update("-".join(parts[:end]) for end in range(2, len(parts) + 1))
    return tokens


def _source_scope_filter(source_key: str) -> dict[str, object]:
    """Return the caller filter on the source scope every point of a canary source carries."""
    return {"source_scope_id": canary_source_scope_id(source_key)}


def _unknown_employees_document() -> CanaryDocument:
    """Return an EMPLOYEES document no corpus holds, so its IDs have the canary IDs' format."""
    return replace(EMPLOYEES_DOCUMENT, name=f"{secrets.token_hex(8)}.md")


def _evidence(chunk_id: str) -> dict[str, object]:
    """Return the ``fetch_evidence`` arguments that read one chunk."""
    return {"items": [{"chunk_id": chunk_id}]}


def _document(document_id: str) -> dict[str, object]:
    """Return the ``get_document_context`` arguments that read one document's first window."""
    return {"document_id": document_id}


def _only_item(result: Mapping[str, object]) -> dict[str, object]:
    """Return the one item of a ``fetch_evidence`` result."""
    items = result["items"]
    assert isinstance(items, list)
    (item,) = items
    assert isinstance(item, dict)
    return item


def _shown_fields(item: Mapping[str, object]) -> dict[str, object]:
    """Return the fields of an evidence item whose value is not blank."""
    return {name: value for name, value in item.items() if value not in BLANK_VALUES}


def _result(answer: _Answer) -> dict[str, object]:
    """Return the structured result of a call that succeeded."""
    assert not answer.is_error, answer.texts
    assert answer.structured is not None
    return answer.structured


def _comparable(answer: _Answer, echoed: str) -> str:
    """Return the whole answer as JSON, with its request ID and the echoed ID replaced."""
    request_id = str(_result(answer)["request_id"])
    text = json.dumps(asdict(answer), sort_keys=True)
    return text.replace(request_id, "<request>").replace(echoed, "<echoed>")


def _record_text(record: logging.LogRecord) -> str:
    """Return a log record's message, any exception it carries, and its extra fields."""
    extras = {
        name: value for name, value in vars(record).items() if name not in PLAIN_RECORD_FIELDS
    }
    formatted = logging.Formatter().format(record)
    return f"{formatted} {json.dumps(extras, default=str, sort_keys=True)}"


def _restricted_mentions(records: Sequence[logging.LogRecord]) -> list[str]:
    """Return the text of every record naming the EMPLOYEES canary's marker, title or text.

    A record names the text when it repeats any ``TEXT_FRAGMENT_LENGTH`` characters of it in
    a row, so a cut-down copy of the text is caught too.
    """
    return [
        text
        for text in (_record_text(record) for record in records)
        if EMPLOYEES_CANARY in text
        or EMPLOYEES_TITLE.search(text)
        or any(fragment in text for fragment in EMPLOYEES_TEXT_FRAGMENTS)
    ]


def _server_log(records: Sequence[logging.LogRecord], echoed: str) -> list[tuple[str, str, str]]:
    """Return the logger, level and text of each server record, with the echoed ID replaced.

    Any logged duration is replaced too, so the two reads' access decisions compare whole.
    """
    return [
        (
            record.name,
            record.levelname,
            LOGGED_DURATION.sub(
                r"\g<1><duration>", _record_text(record).replace(echoed, "<echoed>")
            ),
        )
        for record in records
        if record.name.startswith(SERVER_LOGGERS)
    ]


@asynccontextmanager
async def _session(world: CanarySearchWorld, key_name: str) -> AsyncIterator[_Session]:
    """Open an MCP session as ``key_name`` on the reader catalog served over ``world``.

    The client lists the tools first, as a client does on connecting, so its first call
    runs and logs like every later one.

    Args:
        world: The canary search world to serve.
        key_name: The canary key that calls.

    Yields:
        _Session: The connected client and the served registry's audit trail.
    """
    app, registry = served_world(world)
    async with app.router.lifespan_context(app):
        async with mcp_client(app, f"Bearer {world.keys[key_name]}") as client:
            await client.list_tools()
            yield _Session(client, registry.audit)


async def _call(session: _Session, tool: str, arguments: Mapping[str, object]) -> _Answer:
    """Call ``tool`` and return everything the client received, a failure included."""
    result = await session.client.call_tool(tool, dict(arguments), raise_on_error=False)
    texts = tuple(block.text for block in result.content if isinstance(block, TextContent))
    assert len(texts) == len(result.content)
    structured = result.structured_content
    assert structured is None or isinstance(structured, dict)
    return _Answer(texts, result.is_error, structured)


async def _observed_call(
    world: CanarySearchWorld,
    session: _Session,
    logs: pytest.LogCaptureFixture,
    tool: str,
    arguments: Mapping[str, object],
) -> _ObservedCall:
    """Call ``tool`` once and return its answer, lookups, log records and audit entries."""
    before = world.store.calls["document_facts"]
    audited = len(session.audit.entries)
    logs.clear()
    answer = await _call(session, tool, arguments)
    lookups = world.store.calls["document_facts"] - before
    audit = tuple(
        {name: value for name, value in entry.items() if name not in AUDIT_VOLATILE_FIELDS}
        for entry in session.audit.entries[audited:]
    )
    return _ObservedCall(answer, lookups, tuple(logs.records), audit)


def _listed_source(source_key: str) -> dict[str, object]:
    """Return the ``list_sources`` item of a canary source, as the corpus catalog lists it."""
    source = CANARY_CORPUS.source(source_key)
    project = CANARY_CORPUS.project(source.project_key)
    scope = canary_source_scope_id(source_key)
    return {
        "source_id": scope,
        "name": f"local \u00b7 {scope}",
        "connector_type": "local",
        "ingestion_state": None,
        "last_source_check_at": None,
        "last_successful_source_check_at": None,
        "last_successful_ingestion_at": None,
        "active_document_count": len(_documents_of(source_key)),
        "entity_facets": [],
        "entity_summaries": "disabled",
        "labels": {
            "tenant_id": project.tenant_id,
            "project_id": str(canary_project_id(project.key)),
            "source_id": str(canary_source_id(source_key)),
        },
    }


def _sources(result: Mapping[str, object]) -> list[dict[str, object]]:
    """Return the listed sources of a ``list_sources`` result."""
    sources = result["sources"]
    assert isinstance(sources, list)
    return sources


def _labels(source: Mapping[str, object]) -> dict[str, object]:
    """Return the labels of one listed source, which every corpus source carries."""
    labels = source["labels"]
    assert isinstance(labels, dict)
    return labels


def _renamed(value: object, tool: str) -> str:
    """Return ``value`` as JSON with the tool's name replaced, to compare two tools' answers."""
    return json.dumps(value, sort_keys=True, default=str).replace(tool, "<tool>")


async def _searches(
    world: CanarySearchWorld,
    key_name: str,
    *calls: Mapping[str, object],
) -> list[dict[str, object]]:
    """Call ``vector_search`` once per argument mapping as ``key_name`` over MCP.

    Args:
        world: The canary search world to serve.
        key_name: The canary key that calls.
        *calls: The arguments of each call, in order.

    Returns:
        The structured result of each call, in order.
    """
    async with _session(world, key_name) as session:
        return [_result(await _call(session, SEARCH_TOOL, arguments)) for arguments in calls]


async def test_eng_user_retrieval_finds_only_technical_and_internal_docs(
    world: CanarySearchWorld,
) -> None:
    """eng.user searching each canary token finds the technical and internal sources only.

    Kills: the tool searching with a context the access check did not narrow to the
    caller's grants, which returns the EMPLOYEES, RECRUITING and NOGRANT canaries.
    """
    expected = _expected("eng.user")
    tokens = sorted(ALL_CANARIES)
    calls = [{"query": token, "top_k": 20, "lane": "hybrid"} for token in tokens]

    results = await _searches(world, "eng.user", *calls)

    readable = _documents_of("tech", "arch")
    for token, result in zip(tokens, results, strict=True):
        assert result["ok"] is True, token
        assert _document_ids(result) <= readable, token
        assert _tokens(result) & {token} == expected.must_find & {token}, token
        assert _tokens(result) & expected.never_find == set(), token


async def test_user_filter_on_an_ungranted_source_returns_empty(world: CanarySearchWorld) -> None:
    """eng.user filtering on the EMPLOYEES source scope gets no passage, and the filter still works.

    The same filter on the technical source scope returns that source's documents only.

    Kills: the caller filter combined with the scope by OR, which returns eng.user's
    technical and internal documents for the EMPLOYEES filter.
    """
    employees, tech = await _searches(
        world,
        "eng.user",
        {"query": "CANARY-EMPLOYEES", "top_k": 20, "filters": _source_scope_filter("employees")},
        {"query": "CANARY-TECH", "top_k": 20, "filters": _source_scope_filter("tech")},
    )

    assert employees["ok"] is True
    assert employees["results"] == []
    assert _document_ids(tech) == _documents_of("tech")


async def test_a_page_id_sent_as_a_number_is_refused(world: CanarySearchWorld) -> None:
    """A number on a text key tells the caller to send text, instead of finding nothing.

    Kills: the value check left out of the search, which answers an empty result.
    """
    async with _session(world, "eng.user") as session:
        answer = await _call(
            session, SEARCH_TOOL, {"query": "CANARY-TECH", "filters": {"page_id": 123456}}
        )

    assert answer.is_error
    (text,) = answer.texts
    assert text.startswith("invalid_request: ")
    assert "page_id are exact-match only; pass a string" in text
    assert world.raw_calls == []


async def test_nogroup_user_retrieval_is_empty_without_a_store_call(
    world: CanarySearchWorld,
) -> None:
    """A key without groups gets no passage, before any query embedding or Qdrant call.

    A search by workflow.service afterwards reaches Qdrant, so the recording works.

    Kills: the empty-scope short-circuit bypassed on the MCP path, such as a registry
    that searches the whole tenant for a caller whose scope reaches nothing.
    """
    (nothing,) = await _searches(world, "nogroup.user", {"query": "CANARY-TECH"})
    raw_calls = list(world.raw_calls)
    embed_requests = list(world.embed_requests)
    (control,) = await _searches(world, "workflow.service", {"query": "CANARY-TECH"})

    assert nothing["ok"] is True
    assert nothing["results"] == []
    assert raw_calls == []
    assert embed_requests == []
    assert "CANARY-TECH" in _tokens(control)
    assert world.raw_calls != []


async def test_hr_user_narrowed_to_employees_finds_only_employees_passages(
    world: CanarySearchWorld,
) -> None:
    """hr.user naming the EMPLOYEES source gets EMPLOYEES passages only, from the real engine.

    Its grants also reach the RECRUITING source, which the narrowing leaves out, so a search for
    the RECRUITING canary finds nothing of RECRUITING.

    Kills: the narrowing dropped between the access check and the search, which returns
    RECRUITING passages too.
    """
    calls = [
        {"query": token, "top_k": 20, "source_ids": [EMPLOYEES_SOURCE]}
        for token in ("CANARY-EMPLOYEES", "CANARY-RECRUITING")
    ]

    employees, recruiting = await _searches(world, "hr.user", *calls)

    for result in (employees, recruiting):
        assert result["ok"] is True
        assert _document_ids(result) <= _documents_of("employees")
        assert "CANARY-RECRUITING" not in _tokens(result)
    assert "CANARY-EMPLOYEES" in _tokens(employees)


async def test_eng_user_naming_employees_is_not_found(world: CanarySearchWorld) -> None:
    """eng.user naming the EMPLOYEES source is answered not found, before any embedding or search.

    Kills: the narrowing dropped, which searches eng.user's whole scope and answers ok.
    """
    async with _session(world, "eng.user") as eng:
        with pytest.raises(ToolError) as raised:
            await eng.client.call_tool(
                SEARCH_TOOL, {"query": EMPLOYEES_CANARY, "source_ids": [EMPLOYEES_SOURCE]}
            )

    assert str(raised.value) == "not_found: not found"
    assert world.raw_calls == []
    assert world.embed_requests == []


async def test_fetch_evidence_known_employees_chunk_and_random_chunk_are_identical(
    world: CanarySearchWorld, logs: pytest.LogCaptureFixture
) -> None:
    """eng.user fetching the EMPLOYEES canary chunk gets exactly the answer to a chunk that is missing.

    The random chunk ID has the canary chunk IDs' format, so both reads take the same path to
    the final check. The whole client answer is compared: text blocks, error flag and
    structured result. hr.user, who holds the EMPLOYEES grant, reads the same chunk's text.

    Kills: a read by ID that skips the final check, which hands eng.user the EMPLOYEES text; a
    distinct availability for a chunk outside the grants; a missing chunk that skips the
    permission-store lookup, so a hidden chunk costs one more lookup than a missing one; a
    text block that carries the hidden chunk's title or text, or that differs between the
    hidden and the missing chunk; a log record naming the hidden chunk's title or text, or a
    cut-down copy of the text; a hidden read that logs or audits another outcome than a
    missing one; an access decision line that leaves the compared server log, so the
    comparison no longer shows that both reads leave the same decision.
    """
    random_chunk_id = canary_chunk_id(_unknown_employees_document(), EMPLOYEES_ACTIVE_VERSION)

    async with _session(world, "hr.user") as hr:
        granted = await _call(hr, EVIDENCE_TOOL, _evidence(EMPLOYEES_CHUNK_ID))
    async with _session(world, "eng.user") as eng:
        hidden = await _observed_call(
            world, eng, logs, EVIDENCE_TOOL, _evidence(EMPLOYEES_CHUNK_ID)
        )
        missing = await _observed_call(world, eng, logs, EVIDENCE_TOOL, _evidence(random_chunk_id))

    assert EMPLOYEES_CANARY in json.dumps(_result(granted))
    assert EMPLOYEES_CANARY not in json.dumps(asdict(hidden.answer))
    assert _comparable(hidden.answer, EMPLOYEES_CHUNK_ID) == _comparable(
        missing.answer, random_chunk_id
    )
    assert _shown_fields(_only_item(_result(hidden.answer))) == {
        "chunk_id": EMPLOYEES_CHUNK_ID,
        "availability": "unavailable",
    }
    completions = [_result(read.answer)["completion"] for read in (hidden, missing)]
    assert completions == [UNAVAILABLE_COMPLETION, UNAVAILABLE_COMPLETION]
    assert world.store.calls["document_facts"] >= 1
    assert (hidden.lookups, missing.lookups) == (1, 1)
    assert _restricted_mentions([*hidden.records, *missing.records]) == []
    hidden_log = _server_log(hidden.records, EMPLOYEES_CHUNK_ID)
    assert any(DECISION_EVENT in text for _, _, text in hidden_log)
    assert hidden_log == _server_log(missing.records, random_chunk_id)
    assert hidden.audit
    assert hidden.audit == missing.audit


async def test_a_chunk_id_of_another_format_answers_as_a_hidden_chunk_does(
    world: CanarySearchWorld, logs: pytest.LogCaptureFixture
) -> None:
    """An ID no chunk could have answers eng.user exactly as the EMPLOYEES canary chunk does.

    Kills: an ID of another format refused as malformed or failed as an outage, which tells
    a caller that a hidden chunk's ID is a real one.
    """
    foreign_id = f"random_{secrets.token_hex(8)}"

    async with _session(world, "eng.user") as eng:
        hidden = await _observed_call(
            world, eng, logs, EVIDENCE_TOOL, _evidence(EMPLOYEES_CHUNK_ID)
        )
        foreign = await _observed_call(world, eng, logs, EVIDENCE_TOOL, _evidence(foreign_id))

    assert _comparable(hidden.answer, EMPLOYEES_CHUNK_ID) == _comparable(foreign.answer, foreign_id)
    assert hidden.audit == foreign.audit


async def test_document_context_known_employees_document_and_random_document_are_identical(
    world: CanarySearchWorld, logs: pytest.LogCaptureFixture
) -> None:
    """eng.user reading the EMPLOYEES canary document gets exactly the answer to a missing document.

    The random document ID has the canary document IDs' format. The whole client answer is
    compared: text blocks, error flag and structured result. hr.user, who holds the EMPLOYEES
    grant, reads the same document's text.

    Kills: a read by ID that skips the final check, which hands eng.user the EMPLOYEES window; a
    distinct outcome for a document outside the grants; a missing document that skips the
    permission-store lookup, so a hidden document costs one more lookup than a missing one;
    a text block that differs between the hidden and the missing document; a hidden read
    that logs or audits another outcome than a missing one.
    """
    random_document_id = str(canary_document_id(_unknown_employees_document()))

    async with _session(world, "hr.user") as hr:
        granted = await _call(hr, DOCUMENT_CONTEXT_TOOL, _document(EMPLOYEES_DOCUMENT_ID))
    async with _session(world, "eng.user") as eng:
        hidden = await _observed_call(
            world, eng, logs, DOCUMENT_CONTEXT_TOOL, _document(EMPLOYEES_DOCUMENT_ID)
        )
        missing = await _observed_call(
            world, eng, logs, DOCUMENT_CONTEXT_TOOL, _document(random_document_id)
        )

    assert EMPLOYEES_CANARY in json.dumps(_result(granted))
    assert EMPLOYEES_CANARY not in json.dumps(asdict(hidden.answer))
    assert _comparable(hidden.answer, EMPLOYEES_DOCUMENT_ID) == _comparable(
        missing.answer, random_document_id
    )
    for read in (hidden, missing):
        result = _result(read.answer)
        assert result["outcome"] == "unavailable"
        assert result["chunks"] == []
        assert result["document_title"] is None
    assert (hidden.lookups, missing.lookups) == (1, 1)
    assert _restricted_mentions([*hidden.records, *missing.records]) == []
    hidden_log = _server_log(hidden.records, EMPLOYEES_DOCUMENT_ID)
    assert hidden_log
    assert hidden_log == _server_log(missing.records, random_document_id)
    assert hidden.audit
    assert hidden.audit == missing.audit


async def test_superseded_employees_chunk_by_id_is_unavailable_for_hr_user(
    world: CanarySearchWorld,
) -> None:
    """hr.user fetching version 1 of the EMPLOYEES canary gets it unavailable, before any snapshot read.

    hr.user holds the EMPLOYEES grant, and the active version of the same document reads as available.

    Kills: a check by ID that ignores the version. It keeps the superseded chunk and reads its
    document's snapshot. The reader's own version comparison still hides the text, so the
    snapshot read is what shows the check let the chunk through. Also kills a text block that
    carries the superseded chunk's text.
    """
    async with _session(world, "hr.user") as hr:
        superseded = await _call(
            hr,
            EVIDENCE_TOOL,
            _evidence(canary_chunk_id(EMPLOYEES_DOCUMENT, EMPLOYEES_SUPERSEDED_VERSION)),
        )
        artifact_reads = sum(world.artifacts.calls.values())
        active = await _call(hr, EVIDENCE_TOOL, _evidence(EMPLOYEES_CHUNK_ID))

    assert _only_item(_result(superseded))["availability"] == "unavailable"
    assert STALE_EMPLOYEES_TOKEN not in json.dumps(asdict(superseded))
    assert artifact_reads == 0
    assert _only_item(_result(active))["availability"] == "available"
    assert EMPLOYEES_CANARY in json.dumps(_result(active))


async def test_final_check_outage_fails_the_whole_call_as_unavailable(
    world: CanarySearchWorld,
) -> None:
    """A permission outage during a read by ID fails the call as ``unavailable``.

    hr.user's first read caches its key, so the later reads pass the key check without the
    store and meet the outage at the final check, which reads document facts fresh.

    Kills: the outage swallowed into an ``unavailable`` item or outcome, which hides it as a
    missing item; the outage answered as a tool failure, such as ``backend_unavailable``.
    """
    reads = (
        (EVIDENCE_TOOL, _evidence(EMPLOYEES_CHUNK_ID)),
        (DOCUMENT_CONTEXT_TOOL, _document(EMPLOYEES_DOCUMENT_ID)),
    )
    refusals: list[str] = []
    fact_lookups: list[int] = []

    async with _session(world, "hr.user") as hr:
        granted = await _call(hr, EVIDENCE_TOOL, _evidence(EMPLOYEES_CHUNK_ID))
        key_lookups = world.store.calls["load_key"]
        world.store.fail = True
        for tool, arguments in reads:
            before = world.store.calls["document_facts"]
            with pytest.raises(ToolError) as raised:
                await hr.client.call_tool(tool, arguments)
            refusals.append(str(raised.value))
            fact_lookups.append(world.store.calls["document_facts"] - before)

    assert EMPLOYEES_CANARY in json.dumps(_result(granted))
    assert refusals == [UNAVAILABLE_TEXT, UNAVAILABLE_TEXT]
    assert fact_lookups == [1, 1]
    assert world.store.calls["load_key"] == key_lookups


async def test_hr_user_lists_only_employees_and_recruiting(world: CanarySearchWorld) -> None:
    """hr.user lists exactly the EMPLOYEES and RECRUITING sources over MCP, each with its labels.

    The call runs the real reader over the corpus catalog, and the whole listing is pinned.
    No source outside the grants is named anywhere in the answer, by its labels or its scope.

    Kills: the listing reader left on the snapshot path or otherwise not cut to the grants,
    such as a catalog that lists every source of the tenant; and the listing left closed,
    which answers ``forbidden``.
    """
    async with _session(world, "hr.user") as hr:
        answer = await _call(hr, LIST_SOURCES_TOOL, {})

    result = _result(answer)
    sources = _sources(result)
    serialized = json.dumps(asdict(answer))
    assert {(_labels(item)["project_id"], _labels(item)["source_id"]) for item in sources} == {
        ("canary-project-a", "src_canary_employees"),
        ("canary-project-a", "src_canary_recruiting"),
    }
    assert sources == [_listed_source(key) for key in HR_SOURCE_KEYS]
    assert result["next_cursor"] is None
    assert all(_labels(item)["tenant_id"] != TENANT_B for item in sources)
    assert all(_labels(item)["project_id"] != PROJECT_INTERNAL for item in sources)
    assert "CANARY-ARCH" not in serialized
    assert "CANARY-TENANTB" not in serialized
    for source in CANARY_CORPUS.sources:
        if source.key not in HR_SOURCE_KEYS:
            assert str(canary_source_id(source.key)) not in serialized, source.key
            assert canary_source_scope_id(source.key) not in serialized, source.key


async def test_nogroup_user_lists_nothing(world: CanarySearchWorld) -> None:
    """A key without groups lists no source, and no further page.

    Kills: a scope that reaches nothing read as the whole tenant.
    """
    async with _session(world, "nogroup.user") as nobody:
        result = _result(await _call(nobody, LIST_SOURCES_TOOL, {}))

    assert _sources(result) == []
    assert result["next_cursor"] is None


async def test_list_documents_stays_closed(
    world: CanarySearchWorld, logs: pytest.LogCaptureFixture
) -> None:
    """``list_documents`` is not listed, and a call answers, logs and audits as an unknown tool's.

    ``list_sources`` is listed beside it. The whole client answer and the server's log are
    compared once the tool names are replaced. Both calls are audited under the caller, and
    neither reads the permission store.

    Kills: ``list_documents`` taken out of the closed tools with ``list_sources``, which lists
    it and answers its call as ``forbidden``; a closed tool refused, logged or audited
    differently from an unknown one.
    """
    async with _session(world, "hr.user") as hr:
        listed = [tool.name for tool in await hr.client.list_tools()]
        store_reads = sum(world.store.calls.values())
        closed = await _observed_call(world, hr, logs, LIST_DOCUMENTS_TOOL, {})
        unknown = await _observed_call(world, hr, logs, UNKNOWN_TOOL, {})
        unread = sum(world.store.calls.values()) == store_reads

    assert LIST_DOCUMENTS_TOOL not in listed
    assert LIST_SOURCES_TOOL in listed
    assert closed.answer.is_error
    assert _renamed(asdict(closed.answer), LIST_DOCUMENTS_TOOL) == _renamed(
        asdict(unknown.answer), UNKNOWN_TOOL
    )
    closed_log = _server_log(closed.records, LIST_DOCUMENTS_TOOL)
    assert closed_log
    assert closed_log == _server_log(unknown.records, UNKNOWN_TOOL)
    assert [entry.get("error_type") for entry in closed.audit] == [None, "ValueError"]
    assert [_renamed(entry, LIST_DOCUMENTS_TOOL) for entry in closed.audit] == [
        _renamed(entry, UNKNOWN_TOOL) for entry in unknown.audit
    ]
    assert unread


async def test_a_listed_source_narrows_retrieval(world: CanarySearchWorld) -> None:
    """hr.user's listed EMPLOYEES source, passed by its ``labels.source_id``, narrows a search to EMPLOYEES.

    The EMPLOYEES item is found by its ``source_id``, the source scope, and its labels name the
    ACL source that ``vector_search`` narrows on.

    Kills: the two ID kinds mixed up between the ``list_sources`` output and the
    ``vector_search`` input, such as ``labels.source_id`` carrying the source scope, which
    answers the search not found.
    """
    async with _session(world, "hr.user") as hr:
        listing = _result(await _call(hr, LIST_SOURCES_TOOL, {}))
        employees = next(
            item
            for item in _sources(listing)
            if item["source_id"] == canary_source_scope_id("employees")
        )
        search = _result(
            await _call(
                hr,
                SEARCH_TOOL,
                {"query": "CANARY", "top_k": 20, "source_ids": [_labels(employees)["source_id"]]},
            )
        )

    assert search["ok"] is True
    assert _document_ids(search)
    assert _document_ids(search) <= _documents_of("employees")
    assert "CANARY-RECRUITING" not in _tokens(search)
