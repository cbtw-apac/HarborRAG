"""MCP reads by ID run the final check over the canary world: an embedded Qdrant and real readers.

Every key is synthetic and lives in memory; a test never prints one.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Mapping

import pytest
from acl_support import CanaryAccess, ManualClock, mcp_client, served_app
from fastmcp.exceptions import ToolError
from starlette.applications import Starlette

from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_DOCUMENT_NAME,
    canary_document_id,
)
from harborrag_engine.tools.reader_tools import FetchEvidenceTool, GetDocumentContextTool
from harborrag_engine.tools.references import KnowledgeReferenceStore
from harborrag_runtime.testing.acl_world import (
    CanarySearchWorld,
    canary_chunk_id,
    canary_search_world,
)

pytestmark = [pytest.mark.graybox, pytest.mark.acl, pytest.mark.asyncio]

EMPLOYEES_CANARY = "CANARY-EMPLOYEES"
UNAVAILABLE_TEXT = "unavailable: permissions could not be read; retry later"
_PAYLOAD_INDEX_WARNING = "ignore:Payload indexes have no effect:UserWarning"


def _bearer(key: str) -> str:
    return f"Bearer {key}"


def _canary_document_id(source_key: str) -> str:
    document = next(
        item
        for item in CANARY_CORPUS.documents
        if item.source_key == source_key and item.name == CANARY_DOCUMENT_NAME
    )
    return str(canary_document_id(document))


def _employees_chunk_id() -> str:
    document = next(
        item
        for item in CANARY_CORPUS.documents
        if item.source_key == "employees" and item.name == CANARY_DOCUMENT_NAME
    )
    return canary_chunk_id(document, document.superseded_versions + 1)


BY_ID_TOOLS: dict[str, tuple[Callable[[str], dict[str, object]], str]] = {
    "fetch_evidence": (
        lambda identifier: {"items": [{"chunk_id": identifier}]},
        _employees_chunk_id(),
    ),
    "get_document_context": (
        lambda identifier: {"document_id": identifier},
        _canary_document_id("employees"),
    ),
}
"""Each by-ID tool, how it takes an ID, and the ID of EMPLOYEES's active canary chunk or document."""


def _without_ids(result: Mapping[str, object] | None, *identifiers: str) -> str:
    """Return ``result`` as JSON with its request ID and the given IDs blanked."""
    text = json.dumps({**(result or {}), "request_id": "<request>"}, sort_keys=True)
    for identifier in identifiers:
        text = text.replace(identifier, "<id>")
    return text


def _by_id_app(world: CanarySearchWorld) -> Starlette:
    """Serve the two by-ID tools over the world's readers, verifying keys as the server does."""
    access = CanaryAccess(
        store=world.store, keys=world.keys, clock=ManualClock(), service=world.access
    )
    references = KnowledgeReferenceStore()
    app, _ = served_app(
        access,
        tools=[
            FetchEvidenceTool(knowledge=world.knowledge, references=references),
            GetDocumentContextTool(knowledge=world.knowledge, references=references),
        ],
    )
    return app


@pytest.mark.parametrize("tool", list(BY_ID_TOOLS))
@pytest.mark.filterwarnings(_PAYLOAD_INDEX_WARNING)
async def test_by_id_tools_read_in_scope_and_answer_out_of_grant_like_missing(tool: str) -> None:
    """A read by ID gives an in-scope key the content and an out-of-grant key a missing answer.

    The tools run over the canary world: an embedded Qdrant, the corpus's permission store
    and real readers whose final check runs with the scope the registry opened.

    Kills: the by-ID final check skipped, which hands eng.user the EMPLOYEES text, and a distinct
    answer for an existing document outside the grants.
    """
    arguments, known_id = BY_ID_TOOLS[tool]
    random_id = f"random_{secrets.token_hex(8)}"
    async with canary_search_world() as world:
        app = _by_id_app(world)
        async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
            async with mcp_client(app, _bearer(world.keys["hr.user"])) as hr:
                granted = (await hr.call_tool(tool, arguments(known_id))).structured_content
            async with mcp_client(app, _bearer(world.keys["eng.user"])) as eng:
                hidden = (await eng.call_tool(tool, arguments(known_id))).structured_content
                missing = (await eng.call_tool(tool, arguments(random_id))).structured_content

    assert EMPLOYEES_CANARY in json.dumps(granted)
    assert EMPLOYEES_CANARY not in json.dumps(hidden)
    assert _without_ids(hidden, known_id) == _without_ids(missing, random_id)


@pytest.mark.parametrize("tool", list(BY_ID_TOOLS))
@pytest.mark.filterwarnings(_PAYLOAD_INDEX_WARNING)
async def test_by_id_tools_answer_a_permission_outage_as_unavailable(tool: str) -> None:
    """A permission outage during a read by ID answers ``unavailable``, never a missing item.

    A first read caches hr.user's caller, so the second read passes the key check without
    the store, and the outage reaches the final check, which reads document facts fresh.

    Kills: the final check's outage read as an empty answer, which reports an item hr.user
    may read as missing, and a by-ID tool that reports the outage as ``backend_unavailable``.
    """
    arguments, known_id = BY_ID_TOOLS[tool]
    async with canary_search_world() as world:
        app = _by_id_app(world)
        async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
            async with mcp_client(app, _bearer(world.keys["hr.user"])) as hr:
                granted = (await hr.call_tool(tool, arguments(known_id))).structured_content
                key_lookups = world.store.calls["load_key"]
                fact_lookups = world.store.calls["document_facts"]
                world.store.fail = True
                with pytest.raises(ToolError) as raised:
                    await hr.call_tool(tool, arguments(known_id))

    assert EMPLOYEES_CANARY in json.dumps(granted)
    assert str(raised.value) == UNAVAILABLE_TEXT
    assert world.store.calls["load_key"] == key_lookups
    assert world.store.calls["document_facts"] > fact_lookups
