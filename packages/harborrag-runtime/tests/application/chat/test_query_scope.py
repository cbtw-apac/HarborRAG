"""Scope decisions fail closed and retain tenant-scoped accounting and history."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.models.chat import HarborChatMessage, HarborChatResponse, HarborChatUsage
from harborrag_core.ports.conversation import ConversationTurn
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.context import AccessScope
from harborrag_runtime.application.chat.preparation import ChatTurnResources
from harborrag_runtime.application.chat.query_scope import (
    ScopeCheck,
    check_query_scope,
    scope_history,
)
from harborrag_runtime.chat import ChatPrompt
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory.access import MemoryAccess
from harborrag_runtime.memory.messages import AnswerReader

pytestmark = pytest.mark.unit

SCOPE = AccessScope.whole_tenant(TenantId("ACME"))
FINGERPRINT = SCOPE.fingerprint()
"""The reader's scope fingerprint now; an answer stored under it reaches the scope check."""
OTHER_FINGERPRINT = "b2" * 32
REMOVED = "document-removed"
"""The only document the reader cannot read now."""
UNCITED = "[]"
"""The stored citations of an answer that cites nothing."""
SESSION_ACCESS = MemoryAccess("ACME", "credential", "human", session_id="session-1")


def resources(answer, *, failure=None):
    """Return turn resources whose model answers ``answer`` and whose session holds one turn."""
    response = HarborChatResponse(
        id="scope-1",
        logical_model="tenant-model",
        provider="mock",
        provider_model="model",
        deployment="private",
        message=HarborChatMessage.assistant(answer),
        finish_reason="stop",
        usage=HarborChatUsage(prompt_tokens=10, completion_tokens=4, total_tokens=14),
        estimated_cost_usd=0.001,
    )
    chat = SimpleNamespace(complete=AsyncMock(return_value=response, side_effect=failure))
    memory = SimpleNamespace(
        recent=AsyncMock(
            return_value=(ConversationTurn("My name is A", "Hi A", FINGERPRINT, UNCITED),)
        )
    )
    usage = SimpleNamespace(record=AsyncMock())
    return (
        ChatTurnResources(
            lambda: SimpleNamespace(chat=chat), RuntimeSettings(), memory, usage=usage
        ),
        chat,
        memory,
        usage,
    )


async def _readable(scope, document_ids):
    """Return every document asked about but ``REMOVED``."""
    return frozenset(document_ids) - {REMOVED}


READER = AnswerReader(SCOPE, _readable)


async def gate(configured, query, access, *, model) -> ScopeCheck:
    """Read the scope history as ``READER``, then run the scope check."""
    history = await scope_history(configured, access, reader=READER)
    return await check_query_scope(configured, query, access, history=history, model=model)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["knowledge", "conversation"])
async def test_gate_uses_selected_model_bounded_owned_history_and_records_cost(scope):
    """The scope check uses the chosen model, the owner's last turns, and records its cost."""
    configured, chat, memory, usage = resources(json.dumps({"scope": scope}))
    check = await gate(configured, "What is my name?", SESSION_ACCESS, model="tenant-model")
    assert check.refusal is None
    request = chat.complete.call_args.args[0]
    assert chat.complete.call_args.kwargs["prompt"] is ChatPrompt.QUERY_GATE
    assert request.logical_model == "tenant-model" and request.sensitive
    assert not request.tools and request.max_tokens == 512
    assert request.metadata.tenant_id == "ACME" and request.metadata.user_id == "human"
    assert json.loads(request.messages[0].content)["recent_history"] == [
        {"user": "My name is A", "assistant": "Hi A"}
    ]
    assert memory.recent.call_args.args[0].user_id == "human"
    assert memory.recent.call_args.kwargs["limit"] == 3
    record = usage.record.call_args.args[0]
    assert record.finish_reason == "query_scope_gate"
    assert record.total_tokens == 14 and record.estimated_cost_usd == 0.001


@pytest.mark.asyncio
async def test_unsupported_snake_game_decision_blocks_and_accounts_without_history():
    """An unsupported one-off request is refused and accounted, and reads no history."""
    configured, chat, memory, usage = resources('{"scope":"unsupported"}')
    check = await gate(
        configured,
        "Give me Python code for a snake game",
        MemoryAccess("ACME", "credential", "human"),
        model=None,
    )
    assert check.refusal is not None and "unrelated content" in check.refusal
    memory.recent.assert_not_awaited()
    assert chat.complete.await_count == 1
    assert usage.record.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer", ["yes", "", '{"scope":"unknown"}', '{"scope":"knowledge","override":true}']
)
async def test_invalid_gate_output_never_falls_through_to_generation(answer):
    """An unreadable scope decision fails the turn after its call is accounted."""
    configured, _, _, usage = resources(answer)
    with pytest.raises(HarborUnavailableError):
        await gate(configured, "Question", MemoryAccess("ACME", "c", "u"), model=None)
    usage.record.assert_awaited_once()


@pytest.mark.asyncio
async def test_scope_history_keeps_questions_and_leaves_out_withheld_answers():
    """The scope check sees every question, but only answers the reader may still see.

    An answer stored under another fingerprint, or under none, is sent as ``""``, and so is
    one that cites a document the reader cannot read now.

    Mutants killed: the scope history read without the fingerprint check; a missing
    fingerprint treated as a match; the cited documents not looked up.
    """
    configured, _, memory, _ = resources('{"scope":"knowledge"}')
    memory.recent.return_value = (
        ConversationTurn("Before access control", "legacy answer", citations_json=UNCITED),
        ConversationTurn("Before the change", "old answer", OTHER_FINGERPRINT, UNCITED),
        ConversationTurn(
            "Before the removal",
            "answer about a removed document",
            FINGERPRINT,
            json.dumps([{"n": 1, "document_id": REMOVED}]),
        ),
        ConversationTurn("After the change", "current answer", FINGERPRINT, UNCITED),
    )

    history = await scope_history(configured, SESSION_ACCESS, reader=READER)

    assert history == [
        {"user": "Before access control", "assistant": ""},
        {"user": "Before the change", "assistant": ""},
        {"user": "Before the removal", "assistant": ""},
        {"user": "After the change", "assistant": "current answer"},
    ]


@pytest.mark.asyncio
async def test_usage_outage_cannot_turn_a_rejection_into_acceptance():
    """A usage store outage leaves a refusal a refusal."""
    configured, _, _, usage = resources('{"scope":"unsupported"}')
    usage.record.side_effect = RuntimeError("storage unavailable")
    check = await gate(configured, "Write a game", MemoryAccess("ACME", "c", "u"), model=None)
    assert check.refusal is not None
