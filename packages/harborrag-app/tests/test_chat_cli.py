"""``harborrag chat``: the request the flags build, the answer's table and the failure codes."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from cli_fakes import FakeOperations, serving

from harborrag_app.cli import invoke
from harborrag_app.cli import main as cli
from harborrag_app.operations import LocalOperations, Scope
from harborrag_app.operations.errors import INTERNAL_MESSAGE
from harborrag_app.operations.port import ChatCompletion
from harborrag_app.operations.schemas.chat import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    Citation,
    Usage,
)
from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import HarborNotFoundError, ModeUnavailableError
from harborrag_core.models.errors import HarborEmbedAuthenticationError
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.grants import CallerKind, GrantRole, ResourceRef
from harborrag_runtime.application.chat.completion_request import (
    CompletionCaller,
    CompletionOutcome,
    CompletionRequest,
    ReplayKey,
)
from harborrag_runtime.application.composition.selection import select_access_resources

pytestmark = pytest.mark.unit

_ANSWER = ChatCompletionResponse(
    completion_id="msg_1",
    session_id=None,
    trace_id="t" * 32,
    mode="classic",
    answer="Alex Example owns the DEMO-1 rollout [1].",
    citations=[
        Citation(
            n=1,
            chunk_id="c1",
            document_id="d1",
            title="DEMO-1 rollout plan",
            snippet="Alex Example owns the rollout.",
            url="https://example.atlassian.net/browse/DEMO-1",
            page=None,
        )
    ],
    usage=Usage(
        mode="classic",
        reasoning="off",
        steps=1,
        prompt_tokens=10,
        completion_tokens=5,
        reasoning_tokens=0,
        cost_usd=None,
    ),
)
LOCAL_OPERATOR_LIFETIME = timedelta(hours=1)
"""How long the local operator's in-process credential stays valid."""
UNREACHABLE_CONTROL_DB = "postgresql+asyncpg://harborrag@127.0.0.1:1/harborrag"
"""A control database URL outside dev that nothing connects to, with no password."""


class _ChatService:
    """Application-service stand-in that records each chat caller and answers ``_ANSWER``.

    Attributes:
        callers: The caller of every completion request, in call order.
    """

    callers: list[CompletionCaller]

    def __init__(self) -> None:
        self.callers = []

    async def complete_chat_request(
        self,
        request: CompletionRequest,
        *,
        caller: CompletionCaller,
        replay: ReplayKey,
        validate_body: Callable[[str], object],
    ) -> CompletionOutcome:
        """Record ``caller`` and return the stored ``_ANSWER``."""
        del request, replay, validate_body
        self.callers.append(caller)
        return CompletionOutcome(_ANSWER.model_dump_json(), replayed=False)


class _AccessStoreChatService:
    """Stand-in application service whose chat opens the access store first."""

    async def complete_chat_request(
        self,
        request: CompletionRequest,
        *,
        caller: CompletionCaller,
        replay: ReplayKey,
        validate_body: Callable[[str], object],
    ) -> CompletionOutcome:
        """Open the access store from the environment, as retrieval does on first use.

        An ``AssertionError`` follows when the store opens, because the refusal under test
        never happened.
        """
        del request, caller, replay, validate_body
        select_access_resources()
        raise AssertionError("the access store opened without its database setting")


class _ScopeRecordingOperations(LocalOperations):
    """The real operations over a ``_ChatService``, remembering each chat's scope.

    Attributes:
        chat_service: The chat service the operations call.
        scopes: The scope of every chat completion, in call order.
    """

    chat_service: _ChatService
    scopes: list[Scope]

    def __init__(self) -> None:
        self.chat_service = _ChatService()
        super().__init__(cast(Any, self.chat_service))  # answers the one AppService call chat makes
        self.scopes = []

    async def create_chat_completion(
        self,
        scope: Scope,
        body: ChatCompletionRequest,
        *,
        idempotency_key: str | None,
        trace_id: str,
    ) -> ChatCompletion:
        """Record ``scope``, then answer as ``LocalOperations`` does."""
        self.scopes.append(scope)
        return await super().create_chat_completion(
            scope, body, idempotency_key=idempotency_key, trace_id=trace_id
        )


@pytest.fixture(autouse=True)
def _hermetic(cli_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(cli_project)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("HARBORRAG_TENANT_ID", "HARBORRAG_OUTPUT", "HARBORRAG_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("HARBORRAG_LOG_LEVEL", raising=False)
    monkeypatch.setattr(logging.getLogger("harborrag"), "handlers", [])


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeOperations:
    """Serve the CLI the operations port with ``_ANSWER`` as every chat answer."""
    operations = FakeOperations(
        results={"create_chat_completion": ChatCompletion(_ANSWER, None, replayed=False)}
    )
    monkeypatch.setattr(invoke, "local_operations", serving(operations))
    return operations


@pytest.fixture
def local_chat(monkeypatch: pytest.MonkeyPatch) -> _ScopeRecordingOperations:
    """Serve the CLI the real operations over a chat service that records its callers."""
    operations = _ScopeRecordingOperations()

    @asynccontextmanager
    async def local_operations() -> AsyncIterator[LocalOperations]:
        yield operations

    monkeypatch.setattr(invoke, "local_operations", local_operations)
    return operations


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(["chat", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_chat_json_prints_the_completion_response(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """``-o json`` prints the completion as the response model."""
    code, out, _ = _run(capsys, "hello", "-o", "json")

    assert code == 0
    assert ChatCompletionResponse.model_validate_json(out) == _ANSWER


def test_chat_table_prints_the_answer_then_numbered_citations(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """``-o table`` prints the answer first, then each citation with its number and URL."""
    code, out, _ = _run(capsys, "hello", "-o", "table")

    assert code == 0
    lines = out.splitlines()
    assert lines[0] == _ANSWER.answer
    assert "[1] DEMO-1 rollout plan" in out
    assert "https://example.atlassian.net/browse/DEMO-1" in out
    assert out.index("[1]") > out.index(_ANSWER.answer)


def test_chat_builds_a_non_streaming_request_from_the_flags(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """Session, mode, projects and connections reach the request; nothing is streamed."""
    code, _, _ = _run(
        capsys,
        "hello",
        "--session-id",
        "ses_1",
        "--mode",
        "instant",
        "--project-id",
        "engineering",
        "--project-id",
        "default",
        "--connection-ref",
        "engineering/jira-main",
    )

    assert code == 0
    [call] = fake.calls
    assert call.args[1] == ChatCompletionRequest(
        session_id="ses_1",
        message="hello",
        mode="instant",
        project_ids=["engineering", "default"],
        connections=["engineering/jira-main"],
        stream=False,
    )
    assert call.kwargs["idempotency_key"] is None


def test_chat_without_narrowing_sends_none(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without narrowing flags the request names no project or connection and asks classic."""
    _run(capsys, "hello")

    request = fake.calls[0].args[1]
    assert (request.project_ids, request.connections, request.mode) == (None, None, "classic")


def test_an_unavailable_mode_exits_2(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unavailable mode is a usage error with its 422 code."""
    fake.errors["create_chat_completion"] = ModeUnavailableError("mode 'advanced' is unavailable")

    code, _, err = _run(capsys, "hello", "--mode", "advanced", "-o", "table")

    assert code == 2
    assert err.startswith("error 422 mode_unavailable: ")


def test_a_blank_message_is_a_usage_error_that_does_not_echo_the_message(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """A blank message exits 2 before any operation runs."""
    code, _, err = _run(capsys, "   ")

    assert code == 2
    assert "message" in err
    assert fake.calls == []


def test_the_operation_receives_the_trace_id_the_error_envelope_prints(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """The trace ID printed with an error is the one the operation ran under."""
    fake.errors["create_chat_completion"] = HarborNotFoundError("session ses_x not found")

    code, _, err = _run(capsys, "hello", "--session-id", "ses_x", "-o", "json")

    assert code == 3
    printed = json.loads(err)["error"]["trace_id"]
    assert re.fullmatch(r"[0-9a-f]{32}", printed)
    assert fake.calls[0].kwargs["trace_id"] == printed


@pytest.mark.acl
def test_cli_chat_outside_dev_without_the_access_login_names_the_setting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Outside dev, a chat with no access login prints the error naming the setting.

    The CLI opens the access store only on the first chat, after its setup, so the refusal
    reaches the operation's error report. Nothing connects to a database. Mutant killed:
    ``_reported`` passing a ``HarborConfigurationError`` to ``error_body``, which prints
    the opaque internal error.
    """
    monkeypatch.setenv("HARBORRAG_ENV", "staging")
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", UNREACHABLE_CONTROL_DB)
    monkeypatch.delenv("HARBORRAG_ACCESS_DB_URL", raising=False)
    service = _AccessStoreChatService()
    operations = LocalOperations(cast(Any, service))  # answers the one AppService call chat makes

    @asynccontextmanager
    async def local_operations() -> AsyncIterator[LocalOperations]:
        yield operations

    monkeypatch.setattr(invoke, "local_operations", local_operations)

    code, _, err = _run(capsys, "hello", "-o", "json")

    assert code == 1
    message = json.loads(err)["error"]["message"]
    assert "HARBORRAG_ACCESS_DB_URL" in message
    assert INTERNAL_MESSAGE not in message


def test_a_model_that_refuses_the_key_prints_its_own_error(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """The operator reads why the model failed, which HTTP hides from its callers.

    Mutant killed: ``_reported`` passing a model error to ``error_body``, which prints the
    opaque internal error.
    """
    fake.errors["create_chat_completion"] = HarborEmbedAuthenticationError(
        "AuthenticationError: provider request failed with status 401"
    )

    code, _, err = _run(capsys, "hello", "-o", "json")

    assert code == 1
    assert "failed with status 401" in json.loads(err)["error"]["message"]


@pytest.mark.acl
def test_cli_chat_reads_the_whole_tenant_as_the_local_operator(
    local_chat: _ScopeRecordingOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI chats as the local operator, a reader of the whole tenant it names.

    The operations are the real ones, so the caller is the one ``ChatOps`` hands the chat
    service. The chat's scope still records the CLI's own actor type, never ``api_key``.

    Mutants killed: the CLI scope built without the local operator, which answers 401; its
    grant raised above reader, spread to every tenant, narrowed to a project or placed in
    another tenant; the operator valid for longer than an hour; the actor type taken from
    the service caller for any credential, or the CLI principal presented as an API key.
    """
    tenant = TenantId("ACME")
    before = utc_now()

    code, out, _ = _run(capsys, "hello", "--tenant", str(tenant), "-o", "json")

    assert code == 0
    assert ChatCompletionResponse.model_validate_json(out) == _ANSWER
    [caller] = local_chat.chat_service.callers
    access = caller.access
    [grant] = access.grants
    assert (grant.target, grant.role, grant.group_id) == (
        ResourceRef(tenant),
        GrantRole.READER,
        access.caller.id,
    )
    assert (access.caller.kind, access.caller.tenant_id) == (CallerKind.SERVICE, tenant)
    assert access.group_ids == frozenset({access.caller.id})
    assert access.key_id == "local-operator"
    assert before + LOCAL_OPERATOR_LIFETIME <= access.key_expires_at
    assert access.key_expires_at <= utc_now() + LOCAL_OPERATOR_LIFETIME
    [scope] = local_chat.scopes
    assert (scope.principal.token_kind, scope.actor_type) == ("cli", "user")
