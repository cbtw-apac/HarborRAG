"""Chat narrows every turn to the caller's grants before it reads a catalog or calls a model.

The access service is the real one over the in-memory canary permission store. The
retrieval facade checks requests with that service and searches no vectors; it records
every request it gets. People are synthetic. Each security test names the mutant it kills.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace

import pytest

from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborNoIndexedContentError,
    HarborNotFoundError,
    HarborValidationError,
)
from harborrag_core.contracts.reader import RetrievalLane, RetrievalRequest
from harborrag_core.schemas.ids import DocumentId, SourceId, TenantId
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    canary_source_id,
)
from harborrag_core.security.context import AccessContext, AccessScope, ScopeCoverage
from harborrag_core.security.grants import CallerAccess
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.topology.search import RetrievalMode
from harborrag_engine.security import AccessRequest, AccessService, AccessServiceOptions
from harborrag_runtime.application.chat import ChatClientMixin, ChatExecutionOptions
from harborrag_runtime.application.chat.completion_request import (
    CompletionCaller,
    CompletionRequest,
    ReplayKey,
)
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.contracts import RetrievalResponse
from harborrag_runtime.memory.access import MemoryAccess
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
from harborrag_runtime.retrieval.facades import RetrievalFacade
from harborrag_runtime.testing.acl_world import canary_connection_catalog
from harborrag_runtime.testing.chat_fakes import ChatScript, FakeChatFacade, FakeRuntime
from harborrag_runtime.testing.chat_service_double import (
    ChatServiceFixture,
    FakeConnectionCatalog,
)

from .test_chat_topology_evidence import _packet, _response

pytestmark = [pytest.mark.unit, pytest.mark.acl]

KEY_ENVIRONMENT = "dev"
SETTINGS = RuntimeSettings(chat_retrieval_top_k=50, chat_retrieval_min_relevance=0)
"""Every chat on the canary store keeps every passage retrieval returns."""
REPLAY_KEY = "replay-key-1"
REQUEST_HASH = "0" * 64


@dataclass
class _Clock:
    """A monotonic clock that moves only when a test advances it."""

    now: float = 0.0

    def __call__(self) -> float:
        """Return the current reading."""
        return self.now


class _RecordingRetrieval:
    """Checks requests with the real access service, records searches and returns ``response``."""

    def __init__(self, access: AccessService, response: RetrievalResponse | None = None) -> None:
        self._access = access
        self._response = response
        self.checks: list[AccessRequest] = []
        self.requests: list[RetrievalRequest] = []

    async def check_request(self, caller: CallerAccess, request: AccessRequest) -> AccessContext:
        """Record the request and decide it with the access service."""
        self.checks.append(request)
        return await self._access.check_request(caller, request)

    async def readable_documents(
        self, scope: AccessScope, document_ids: Collection[DocumentId]
    ) -> frozenset[DocumentId]:
        """Look the documents up with the access service."""
        return await self._access.readable_documents(scope, document_ids)

    async def search(self, request: RetrievalRequest) -> RetrievalResponse:
        """Record the search and return the scripted response, empty by default."""
        self.requests.append(request)
        if self._response is not None:
            return self._response
        return RetrievalResponse("retrieval-1", RetrievalLane.HYBRID, results=(), diagnostics={})


class _RecordedProjects(set[str]):
    """The projects the project store knows, remembering every lookup."""

    def __init__(self, *projects: str) -> None:
        super().__init__(projects)
        self.lookups: list[object] = []

    def __contains__(self, project_id: object) -> bool:
        """Record the lookup and answer it."""
        self.lookups.append(project_id)
        return super().__contains__(project_id)


class _ChatApp(ChatServiceFixture, ChatClientMixin):
    """The production chat service and session client over the canary connections."""

    def __init__(
        self,
        retrieval: _RecordingRetrieval,
        chat: FakeChatFacade,
        catalog: FakeConnectionCatalog | None = None,
    ) -> None:
        self.conversations = InMemoryConversationMemory()
        self.known_projects = _RecordedProjects(PROJECT_A, PROJECT_INTERNAL, PROJECT_B)
        self.tenant_projects = {}
        self._compose_chat()
        self.chat_runtime = FakeRuntime(chat, retrieval)  # type: ignore[arg-type]  # a recording facade stands in for the real one
        self.catalog = catalog or canary_connection_catalog()
        self.use_chat_settings(SETTINGS)


@dataclass
class _World:
    """The canary permission store, the access service over it and a chat app."""

    store: InMemoryAccessStore
    keys: dict[str, str]
    clock: _Clock
    access: AccessService
    retrieval: _RecordingRetrieval
    chat: FakeChatFacade
    app: _ChatApp

    async def caller(self, key_name: str) -> CallerAccess:
        """Return the caller of a corpus key as the key check finds it now."""
        return await self.access.context_for_key(self.keys[key_name])


def _world(
    *,
    answer: str = "ok",
    response: RetrievalResponse | None = None,
    catalog: FakeConnectionCatalog | None = None,
) -> _World:
    store, keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS, environment=KEY_ENVIRONMENT)
    clock = _Clock()
    access = AccessService(
        store, AccessServiceOptions(environment=KEY_ENVIRONMENT), monotonic=clock
    )
    retrieval = _RecordingRetrieval(access, response)
    chat = FakeChatFacade(ChatScript(answer=answer))
    app = _ChatApp(retrieval, chat, catalog)
    return _World(store, dict(keys), clock, access, retrieval, chat, app)


async def _ask(world: _World, key_name: str, **options: object) -> None:
    """Ask one instant one-off question as the corpus key ``key_name``."""
    caller = await world.caller(key_name)
    await world.app.chat_completion(
        "Which runbooks cover the release?",
        tenant_id=TENANT_A,
        principal_id=caller.caller.principal_id,
        options=ChatExecutionOptions(access=caller, mode="instant", **options),  # type: ignore[arg-type]  # keyword options of the dataclass
    )


def _partial(*source_keys: str) -> AccessScope:
    return AccessScope(
        tenant_id=TenantId(TENANT_A),
        coverage=ScopeCoverage.PARTIAL,
        source_ids=frozenset(canary_source_id(key) for key in source_keys),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key_name", "options", "reads_catalog"),
    [
        pytest.param(
            "hr.user", {"project_ids": (PROJECT_INTERNAL,)}, False, id="one_off_internal_eng"
        ),
        pytest.param(
            "eng.user", {"project_ids": (PROJECT_B,)}, False, id="one_off_tenantb_project"
        ),
        pytest.param("eng.user", {"project_ids": ("prj_random",)}, False, id="one_off_random"),
        pytest.param(
            "eng.user",
            {"connections": (f"{PROJECT_A}/employees",)},
            True,
            id="connection_employees_for_eng",
        ),
        pytest.param(
            "eng.user",
            {"connections": (f"{PROJECT_INTERNAL}/unknown",)},
            True,
            id="connection_unknown",
        ),
        pytest.param(
            "hr.user",
            {"connections": (f"{PROJECT_INTERNAL}/arch",)},
            False,
            id="connection_in_ungranted_project",
        ),
    ],
)
async def test_chat_narrowing_outside_grants_is_identical_not_found(
    key_name: str, options: dict[str, object], *, reads_catalog: bool
) -> None:
    """A project or connection outside the grants gives one not-found, before any catalog read.

    ``canary-internal-eng`` is asked by ``hr.user``, since ``eng.user`` holds that project.
    Kills the mutants: the catalog read before narrowing (a one-off case reads the
    catalog), connection-ref projects not narrowed (``named = projects``, so a connection
    in a project wholly outside the grants reads the catalog first), the
    ``require_project`` loop kept before narrowing (the project store is read, and an
    unknown project is a 422), ``UnknownReferenceError`` kept for an unknown connection
    (422 against 404), and the connections' sources never narrowed into the scope (the EMPLOYEES
    connection answers).
    """
    world = _world()

    with pytest.raises(HarborNotFoundError) as raised:
        await _ask(world, key_name, **options)

    assert type(raised.value) is HarborNotFoundError
    assert (str(raised.value), getattr(raised.value, "details", None)) == ("not found", None)
    assert bool(world.app.catalog.reads) is reads_catalog
    assert world.app.known_projects.lookups == []  # type: ignore[attr-defined]
    assert world.retrieval.requests == []
    assert (world.chat.requests, world.chat.gate_requests) == ([], [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "project_id",
    [PROJECT_INTERNAL, "prj_random", PROJECT_B],
    ids=["ungranted", "unknown", "other_tenant"],
)
async def test_chat_session_on_an_ungranted_project_is_not_found(project_id: str) -> None:
    """A session on a project outside the grants is the one not-found, and none is created.

    The project store is not read, so an unknown project cannot answer differently.
    Kills the mutants: the session created, or the project looked up, before narrowing.
    """
    world = _world()
    caller = await world.caller("hr.user")
    owner = MemoryAccess(TENANT_A, caller.caller.principal_id, "hr.user", project_id)

    with pytest.raises(HarborNotFoundError) as raised:
        await world.app.start_chat_session(owner, title=None, caller=caller)

    assert type(raised.value) is HarborNotFoundError
    assert (str(raised.value), getattr(raised.value, "details", None)) == ("not found", None)
    assert world.app.known_projects.lookups == []  # type: ignore[attr-defined]
    listed = await world.app.conversations.list_conversations(tenant_id=TENANT_A, user_id="hr.user")
    assert listed.conversations == ()
    created = await world.app.start_chat_session(
        replace(owner, project_id=PROJECT_A), title=None, caller=caller
    )
    assert created.data["project_id"] == PROJECT_A


@pytest.mark.asyncio
async def test_chat_on_an_unknown_or_foreign_session_is_the_one_not_found() -> None:
    """A turn on an unknown session, or on another user's, gets the narrowing not-found.

    The envelope is the one a project outside the grants gets, so a session ID tells the
    caller nothing more. Kills the mutant: the session lookup raising its own message,
    such as ``"Conversation session was not found"``.
    """
    world = _world()
    caller = await world.caller("hr.user")
    owner = MemoryAccess(TENANT_A, caller.caller.principal_id, "hr.user", PROJECT_A)
    created = await world.app.start_chat_session(owner, title=None, caller=caller)

    for session_id in ("ses_missing", created.data["session_id"]):
        with pytest.raises(HarborNotFoundError) as raised:
            await _ask(world, "eng.user", session_id=session_id)

        assert type(raised.value) is HarborNotFoundError
        assert (str(raised.value), getattr(raised.value, "details", None)) == ("not found", None)
    assert world.retrieval.requests == []
    assert (world.chat.requests, world.chat.gate_requests) == ([], [])


@pytest.mark.asyncio
async def test_chat_without_a_caller_is_refused_before_any_read() -> None:
    """A turn without a verified caller is refused before any catalog, retrieval or model call.

    Kills the mutant: a missing caller treated as the whole tenant.
    """
    world = _world()

    with pytest.raises(HarborAuthError):
        await world.app.chat_completion(
            "Which runbooks cover the release?",
            tenant_id=TENANT_A,
            principal_id="user:usr_anonymous",
            options=ChatExecutionOptions(mode="instant", project_ids=(PROJECT_A,)),
        )

    assert world.app.catalog.reads == []
    assert (world.retrieval.checks, world.retrieval.requests) == ([], [])
    assert (world.chat.validated, world.chat.requests, world.chat.gate_requests) == ([], [], [])


@pytest.mark.asyncio
async def test_chat_retrieval_carries_the_narrowed_scope() -> None:
    """Retrieval gets the scope narrowed to the named project, then to the named connection.

    Kills the mutant: chat passing the un-narrowed context, so a connection-narrowed turn
    reads every grant.
    """
    world = _world()

    await _ask(world, "hr.user", project_ids=(PROJECT_A,))
    await _ask(world, "hr.user", connections=(f"{PROJECT_A}/recruiting",))

    narrowed = [request.access.scope for request in world.retrieval.requests]
    assert narrowed == [_partial("employees", "recruiting"), _partial("recruiting")]
    assert {request.access.tenant_id for request in world.retrieval.requests} == {TENANT_A}


@pytest.mark.asyncio
async def test_chat_retrieves_flat_even_when_graph_search_is_configured() -> None:
    """A classic turn searches flat, observes no graph and adds no graph guidance.

    Kills the mutant: ``chat_retrieval_graph_search`` honoured.
    """
    world = _world(answer="Grounded in [1].", response=_response())
    world.app.use_chat_settings(SETTINGS.model_copy(update={"chat_retrieval_graph_search": True}))
    caller = await world.caller("eng.user")

    await world.app.chat_completion(
        "Why?",
        tenant_id=TENANT_A,
        principal_id=caller.caller.principal_id,
        options=ChatExecutionOptions(access=caller, mode="classic"),
    )

    (request,) = world.retrieval.requests
    assert (request.mode, request.observe_graph) == (RetrievalMode.FLAT, False)
    packet = _packet(str(world.chat.requests[-1].messages[-1].content))
    assert len(packet["original_passages"]) == 1
    assert packet["generated_guidance"] == {}


@pytest.mark.asyncio
async def test_chat_reports_no_indexed_content_from_the_callers_connections_only() -> None:
    """Published documents in connections the caller may not read count for nothing.

    ``hr.user`` reads EMPLOYEES and RECRUITING of project A, which hold no published document, while
    TECH and FINANCE do. The turn is refused as having nothing indexed, as it would be if
    nothing at all were published, and nothing is searched.

    Kills the mutant: published state and source scopes taken from every connection of the
    project, which answers 200 and tells the caller that unreadable connections hold data.
    """
    catalog = FakeConnectionCatalog()
    for key, documents in (("employees", 0), ("recruiting", 0), ("tech", 3), ("finance", 3)):
        catalog.add(
            PROJECT_A,
            f"{PROJECT_A}/{key}",
            (f"canary-{key}",),
            source_id=canary_source_id(key),
            documents=documents,
        )
    world = _world(catalog=catalog)

    with pytest.raises(HarborNoIndexedContentError):
        await _ask(world, "hr.user", project_ids=(PROJECT_A,))

    assert world.retrieval.requests == []
    assert world.chat.requests == []


async def _complete(world: _World, key_name: str) -> str:
    """Answer the same one-off question with the same ``Idempotency-Key`` as ``key_name``."""
    caller = await world.caller(key_name)
    user_id = str(caller.caller.id)
    outcome = await world.app.complete_chat_request(
        CompletionRequest(
            message="Which runbooks cover the release?",
            session_id=None,
            mode="instant",
            filters=None,
            project_ids=(),
            connections=(),
            trace_id="t" * 32,
        ),
        caller=CompletionCaller(TENANT_A, caller.caller.principal_id, user_id, caller),
        replay=ReplayKey(REPLAY_KEY, REQUEST_HASH),
        validate_body=lambda body: None,
    )
    return outcome.body


@pytest.mark.asyncio
async def test_replay_key_is_bound_to_the_callers_scope() -> None:
    """After a grant is revoked, the same key and body no longer replay the stored answer.

    Kills the mutant: the scope fingerprint not folded into the claim, so the stored
    answer replays after revocation.
    """
    world = _world()
    await _complete(world, "hr.user")
    world.store.revoke_grant("HR", "employees")
    world.clock.now += 61

    with pytest.raises(HarborValidationError) as raised:
        await _complete(world, "hr.user")

    assert raised.value.details == {"field": "Idempotency-Key"}
    assert len(world.chat.requests) == 1
    caller = await world.caller("hr.user")
    assert SourceId(canary_source_id("employees")) not in {
        grant.target.source_id for grant in caller.grants
    }


@pytest.mark.asyncio
async def test_replay_never_crosses_callers() -> None:
    """Two callers sending the same key and body each get their own answer.

    Kills the mutant: the replay claim keyed by tenant and key only.
    """
    world = _world()

    await _complete(world, "hr.user")
    await _complete(world, "eng.user")

    assert len(world.chat.requests) == 2


def test_chat_fixture_refuses_to_hand_out_a_real_retrieval_facade() -> None:
    """``ChatServiceFixture.retrieval`` is only the fake's, never the canary world's facade."""
    world = _world()
    world.app.chat_runtime = FakeRuntime(world.chat, RetrievalFacade(object()))  # type: ignore[arg-type]  # never opened

    with pytest.raises(TypeError, match="not a FakeRetrievalFacade"):
        _ = world.app.retrieval
