"""LocalOperations runs the settings and chat operations, and every operation checks its role."""

from __future__ import annotations

import inspect
from dataclasses import replace
from typing import Any

import pytest
from app_test_fixtures import MockAppService

from harborrag_app.operations import (
    LocalOperations,
    Operations,
    Scope,
    Tagged,
)
from harborrag_app.operations.contract import OPERATIONS
from harborrag_app.operations.principal import Principal
from harborrag_app.operations.schemas.chat import ChatCompletionRequest, ChatSessionCreateRequest
from harborrag_core.config_store import SettingChange
from harborrag_core.contracts.errors import HarborAuthError
from harborrag_core.domain.member import ROLE_ORDER, Role
from harborrag_runtime.application.control_plane.settings_service import (
    SettingsPatch,
    SettingsPatched,
    SettingsRead,
)
from harborrag_runtime.testing.chat_fakes import tenant_reader

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_WORKSPACE = "connection:default/harborrag-workspace"
_QUESTION = ChatCompletionRequest.model_validate({"message": "Explain the release"})
_ROLE_BELOW = {rank + 1: role for role, rank in ROLE_ORDER.items()}


class _Settings:
    """Settings service double that records what the operations asked for."""

    def __init__(self) -> None:
        self.reads: list[dict[str, Any]] = []
        self.patches: list[dict[str, Any]] = []

    async def read(
        self, *, tenant_id: str, level: str | None, effective: bool, role: Role
    ) -> SettingsRead:
        """Record the request and answer revision 3 of ``level``."""
        self.reads.append(
            {"tenant_id": tenant_id, "level": level, "effective": effective, "role": role}
        )
        return SettingsRead(level or "tenant", 3, {"chunking.max_tokens": 384})

    async def patch(self, *, tenant_id: str, request: SettingsPatch, actor: str) -> SettingsPatched:
        """Record the request and answer revision 4 with one change."""
        self.patches.append({"tenant_id": tenant_id, "request": request, "actor": actor})
        change = SettingChange(
            request.level or "tenant", "chunking.max_tokens", 384, 300, "next_ingestion"
        )
        return SettingsPatched(4, request.dry_run, (change,))

    def schema(self) -> dict[str, Any]:
        return {"groups": []}


class _App(MockAppService):
    """Mock app service with a settings double and one indexed engineering connection."""

    def __init__(self) -> None:
        super().__init__()
        self.settings_service = _Settings()
        self.known_projects = {"engineering"}
        self.catalog.add(
            "engineering",
            "engineering/jira-main",
            ("scope-jira",),
            source_id="src_jira_main",
            documents=3,
        )


class _Untouchable:
    """App service stand-in that fails the test when an operation reaches it."""

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"the operation used the service before its role check: {name}")


def _scope(role: Role = "reader", user_id: str = "alex@example.com") -> Scope:
    principal = Principal("u_demo", role, frozenset({"acme"}), user_id=user_id)
    return Scope(principal, "acme", access=tenant_reader("acme"))


@pytest.fixture
def app() -> _App:
    """The app service double the operations run against."""
    return _App()


@pytest.fixture
def operations(app: _App) -> LocalOperations:
    """The local operations over ``app``."""
    return LocalOperations(app)


async def test_read_settings_passes_the_callers_role_and_tags_the_revision(
    operations: LocalOperations, app: _App
) -> None:
    """A settings read carries the caller's role and answers the revision as an ETag."""
    read = await operations.read_settings(_scope("editor"), level=_WORKSPACE, effective=False)

    assert isinstance(read, Tagged)
    assert app.settings_service.reads == [
        {"tenant_id": "acme", "level": _WORKSPACE, "effective": False, "role": "editor"}
    ]
    assert read.etag == 'W/"rev-3"'
    assert (read.body.level, read.body.revision) == (_WORKSPACE, "rev_3")


async def test_patch_settings_tags_the_new_revision_and_records_the_actor(
    operations: LocalOperations, app: _App
) -> None:
    """A settings patch answers the new revision and records who made it."""
    patched = await operations.patch_settings(
        _scope("admin"),
        {"chunking.max_tokens": 300},
        level="project:engineering",
        dry_run=False,
        reindex=False,
        if_match='W/"rev-3"',
    )

    assert patched.etag == 'W/"rev-4"'
    assert patched.body.revision == "rev_4"
    assert patched.body.changed[0].model_dump(by_alias=True) == {
        "key": "chunking.max_tokens",
        "from": 384,
        "to": 300,
        "applies": "next_ingestion",
    }
    assert app.settings_service.patches[0]["actor"] == "u_demo"
    assert app.settings_service.patches[0]["request"].expected_revision == 3


async def test_a_replayed_completion_is_flagged_and_answers_the_same_body(
    operations: LocalOperations,
) -> None:
    """A completion repeated under one idempotency key is flagged and answers the same body."""
    first = await operations.create_chat_completion(
        _scope(), _QUESTION, idempotency_key="request-1", trace_id="trace-1"
    )
    again = await operations.create_chat_completion(
        _scope(), _QUESTION, idempotency_key="request-1", trace_id="trace-2"
    )

    assert (first.replayed, again.replayed) == (False, True)
    assert first.body is not None
    assert again.body is not None
    assert again.body.model_dump_json() == first.body.model_dump_json()


async def test_a_streamed_completion_is_framed_as_events(operations: LocalOperations) -> None:
    """A streamed completion answers server-sent event frames, not a body."""
    streamed = ChatCompletionRequest.model_validate(
        {"message": "Explain the release", "stream": True}
    )

    completion = await operations.create_chat_completion(
        _scope(), streamed, idempotency_key=None, trace_id="trace-1"
    )

    assert completion.body is None
    assert completion.events is not None
    frames = [frame async for frame in completion.events]
    lines = [frame.split(b"\n") for frame in frames]
    ids = [int(pair[0].removeprefix(b"id: ")) for pair in lines]
    names = [pair[1] for pair in lines]
    assert ids == list(range(1, len(frames) + 1))
    assert names[:3] == [
        b"event: run.started",
        b"event: retrieval.results",
        b"event: message.delta",
    ]
    assert names[-2:] == [b"event: usage", b"event: run.completed"]
    assert all(name == b"event: citation" for name in names[3:-2])


async def test_chat_sessions_are_listed_for_their_own_user_only(
    operations: LocalOperations,
) -> None:
    """A user lists only their own chat sessions."""
    created = await operations.create_chat_session(
        _scope(), ChatSessionCreateRequest(project_id="engineering")
    )

    own = await operations.list_chat_sessions(_scope(), cursor=None, limit=20, q=None)
    other = await operations.list_chat_sessions(
        _scope(user_id="sam@example.com"), cursor=None, limit=20, q=None
    )
    messages = await operations.list_conversation_messages(
        _scope(), created.session_id, cursor=None, limit=20
    )

    assert [session.session_id for session in own.items] == [created.session_id]
    assert other.items == []
    assert messages.items == []


@pytest.mark.parametrize("name", ["create_chat_completion", "create_chat_session"])
async def test_chat_operations_refuse_a_scope_no_key_check_built(name: str) -> None:
    """A chat turn or a new session needs the caller a key check verified, before any read.

    Kills the mutant: a scope without a verified caller let through to the chat service.
    """
    scope = replace(_scope(), access=None)
    body = _QUESTION if name == "create_chat_completion" else ChatSessionCreateRequest()
    extra = (
        {"idempotency_key": None, "trace_id": "trace-1"} if name == "create_chat_completion" else {}
    )

    with pytest.raises(HarborAuthError) as refused:
        await getattr(LocalOperations(_Untouchable()), name)(scope, body, **extra)

    assert str(refused.value) == "missing or invalid credentials"


async def test_message_history_refuses_a_scope_no_key_check_built() -> None:
    """Reading a session's messages needs the caller a key check verified, before any read.

    Kills the mutant: history read for a scope without a verified caller, whose scope
    fingerprint nothing could compute.
    """
    scope = replace(_scope(), access=None)

    with pytest.raises(HarborAuthError) as refused:
        await LocalOperations(_Untouchable()).list_conversation_messages(
            scope, "ses_1", cursor=None, limit=20
        )

    assert str(refused.value) == "missing or invalid credentials"


async def test_the_operations_table_names_every_port_method() -> None:
    """The port's methods are exactly the registry entries served through it."""
    methods = {name for name in dir(Operations) if not name.startswith("_")}

    assert methods == {name for name, spec in OPERATIONS.items() if spec.port}


@pytest.mark.parametrize(
    "name", [name for name, spec in OPERATIONS.items() if spec.port and spec.role != "reader"]
)
async def test_each_operation_refuses_the_role_below_its_own_before_any_service_call(
    name: str,
) -> None:
    """Each port operation refuses the role below its own before it touches the app service.

    Entries served outside the port (``port=False``) have no ``LocalOperations`` method.
    """
    below = _ROLE_BELOW[ROLE_ORDER[OPERATIONS[name].role]]
    method = getattr(LocalOperations(_Untouchable()), name)
    required = [
        parameter.name
        for parameter in list(inspect.signature(method).parameters.values())[1:]
        if parameter.default is inspect.Parameter.empty
    ]

    with pytest.raises(HarborAuthError) as refused:
        await method(_scope(below), **dict.fromkeys(required))

    assert type(refused.value) is HarborAuthError
