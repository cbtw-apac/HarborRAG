"""A session created for a human must still be found when that human returns.

Conversations are keyed by the end user, not by the credential that carried
the request, so the identity used to create a session and the identity used
to complete on it have to be the same one. When one service credential fronts
several people -- the deployment this change exists for -- creating as the
credential and completing as the person would make every turn look like an
unknown session, which no fake that creates and completes under one identity
can catch.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.domain.project import Project
from harborrag_core.testing.control_plane_fakes import FakeProjectRepository
from harborrag_runtime.application.chat import ChatExecutionOptions
from harborrag_runtime.application.composition.factories import AppServiceFactories
from harborrag_runtime.application.composition.service import AppService
from harborrag_runtime.memory.access import MemoryAccess
from harborrag_runtime.testing.chat_fakes import (
    FakeChatFacade,
    FakeRetrievalFacade,
    FakeRuntime,
    tenant_reader,
)

from ..application_fixtures import FakeComposition

pytestmark = pytest.mark.unit

READER_ACCESS = tenant_reader("ACME")
"""A person who may read the whole ACME tenant; the fake retrieval skips narrowing."""

TENANT = "ACME"
PRINCIPAL = "svc-1"
USER = "alice@example.com"


def _service(runtime: object) -> AppService:
    return AppService(
        FakeComposition({"runtime": {"ready": True}}),
        factories=AppServiceFactories(
            retrieval_runtime=lambda _settings, _access: runtime,  # type: ignore[arg-type]  # a FakeRuntime stands in for the SDK
        ),
    )


@pytest.mark.asyncio
async def test_a_chat_session_created_for_a_user_is_found_on_that_user_s_turn() -> None:
    """A session created for a user is found when that user takes a turn."""
    service = _service(FakeRuntime(FakeChatFacade(), FakeRetrievalFacade()))

    created = await service.create_chat_session(
        tenant_id=TENANT,
        principal_id=PRINCIPAL,
        user_id=USER,
    )
    session_id = str(created.data["session_id"])

    assert await service.chat_session_exists(
        session_id, tenant_id=TENANT, principal_id=PRINCIPAL, user_id=USER
    )
    result = await service.chat_completion(
        "Hello",
        tenant_id=TENANT,
        principal_id=PRINCIPAL,
        options=ChatExecutionOptions(access=READER_ACCESS, session_id=session_id, user_id=USER),
    )
    assert result.ok is True


@pytest.mark.asyncio
async def test_another_user_on_the_same_credential_does_not_see_that_session() -> None:
    """A different user on the same credential cannot use the session."""
    service = _service(FakeRuntime(FakeChatFacade(), FakeRetrievalFacade()))

    created = await service.create_chat_session(
        tenant_id=TENANT,
        principal_id=PRINCIPAL,
        user_id=USER,
    )
    session_id = str(created.data["session_id"])

    assert not await service.chat_session_exists(
        session_id, tenant_id=TENANT, principal_id=PRINCIPAL, user_id="bob@example.com"
    )


@pytest.mark.asyncio
async def test_an_omitted_user_id_still_falls_back_to_the_principal() -> None:
    """The CLI and ``auth_mode=none`` pass no claim; both halves must agree."""
    service = _service(FakeRuntime(FakeChatFacade(), FakeRetrievalFacade()))

    created = await service.create_chat_session(tenant_id=TENANT, principal_id=PRINCIPAL)
    session_id = str(created.data["session_id"])

    result = await service.chat_completion(
        "Hello",
        tenant_id=TENANT,
        principal_id=PRINCIPAL,
        options=ChatExecutionOptions(access=READER_ACCESS, session_id=session_id),
    )
    assert result.ok is True


def _access(user_id: str = USER, session_id: str | None = None) -> MemoryAccess:
    return MemoryAccess(
        tenant_id=TENANT,
        principal_id=PRINCIPAL,
        user_id=user_id,
        session_id=session_id,
    )


@pytest.mark.asyncio
async def test_a_named_session_is_listed_for_its_owner_only() -> None:
    """The composed service wires the directory over the same conversations.

    Another person on the same credential has no conversations at all.
    """
    service = _service(FakeRuntime(FakeChatFacade(), FakeRetrievalFacade()))

    created = await service.create_chat_session(
        tenant_id=TENANT,
        principal_id=PRINCIPAL,
        user_id=USER,
        title="Runbook triage",
    )
    session_id = str(created.data["session_id"])

    listed = await service.list_conversations(_access())
    conversations = listed.data["items"]
    assert isinstance(conversations, list)
    assert [(row["session_id"], row["title"]) for row in conversations] == [
        (session_id, "Runbook triage")
    ]
    other = await service.list_conversations(_access("bob@example.com"))
    assert other.data["items"] == []


@pytest.mark.asyncio
async def test_renaming_and_reading_a_session_go_through_the_owner_identity() -> None:
    """Renaming and reading a session act on the owning user's identity."""
    service = _service(FakeRuntime(FakeChatFacade(), FakeRetrievalFacade()))

    created = await service.create_chat_session(
        tenant_id=TENANT,
        principal_id=PRINCIPAL,
        user_id=USER,
    )
    session_id = str(created.data["session_id"])
    await service.chat_completion(
        "Hello",
        tenant_id=TENANT,
        principal_id=PRINCIPAL,
        options=ChatExecutionOptions(access=READER_ACCESS, session_id=session_id, user_id=USER),
    )

    renamed = await service.rename_conversation(_access(session_id=session_id), title="Greetings")
    messages = await service.conversation_messages(
        _access(session_id=session_id), caller=READER_ACCESS
    )

    assert renamed.data == {"session_id": session_id, "title": "Greetings"}
    rows = messages.data["items"]
    assert isinstance(rows, list)
    assert [row["role"] for row in rows] == ["assistant", "user"]
    assert [row["redacted"] for row in rows] == [False, False]


@pytest.mark.asyncio
async def test_a_session_is_scoped_only_to_a_project_of_its_tenant() -> None:
    """A session can be scoped only to a project of its own tenant."""
    composition = FakeComposition({"runtime": {"ready": True}})
    composition.control_plane = SimpleNamespace(  # type: ignore[assignment]  # only these are read
        access_admin=None,
        projects=FakeProjectRepository(
            {
                "demo": Project(id="demo", name="demo", collection="c-demo", tenant_id=TENANT),
                "globex-hr": Project(
                    id="globex-hr", name="globex-hr", collection="c-hr", tenant_id="GLOBEX"
                ),
            }
        ),
    )
    service = AppService(
        composition,
        factories=AppServiceFactories(
            retrieval_runtime=lambda _settings, _access: FakeRuntime(  # type: ignore[arg-type]  # a FakeRuntime stands in for the SDK
                FakeChatFacade(), FakeRetrievalFacade()
            ),
        ),
    )

    created = await service.create_chat_session(
        tenant_id=TENANT, principal_id=PRINCIPAL, user_id=USER, project_id="demo"
    )
    for foreign in ("globex-hr", "nope"):
        with pytest.raises(HarborNotFoundError):
            await service.create_chat_session(
                tenant_id=TENANT, principal_id=PRINCIPAL, user_id=USER, project_id=foreign
            )

    assert created.data["project_id"] == "demo"
    listed = await service.list_conversations(_access())
    assert [row["project_id"] for row in listed.data["items"]] == ["demo"]
