"""A shared corpus never widens what chat reads beyond the caller's grants.

Chat retrieves with the access context the caller's key check gave, as ``POST /v1/search``
does. The corpus-sharing settings no longer reach chat retrieval.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.context import AccessScope, ScopeCoverage
from harborrag_core.security.grants import ResourceRef
from harborrag_runtime.application.chat import ChatApplicationService, ChatExecutionOptions
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory import ConversationIdentity
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
from harborrag_runtime.testing.chat_fakes import (
    FakeChatFacade,
    FakeRetrievalFacade,
    FakeRuntime,
    tenant_reader,
)

pytestmark = pytest.mark.unit

SOURCE = SourceId("src_docs")


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_tenant_id", ["ACME", "*"])
async def test_a_shared_corpus_does_not_widen_chat_beyond_the_callers_grants(
    shared_tenant_id: str,
) -> None:
    """A caller granted one source searches that source only, even in a shared corpus.

    Kills the mutant: the corpus-sharing settings stamped onto chat's access, which would
    let the shared tenant's chat skip the caller's grants.
    """
    reader = tenant_reader("ACME")
    (grant,) = reader.grants
    caller = replace(
        reader,
        grants=(replace(grant, target=ResourceRef(TenantId("ACME"), ProjectId("demo"), SOURCE)),),
    )
    memory = InMemoryConversationMemory()
    await memory.create(ConversationIdentity("ACME", "reader-1", "session-1", "reader-1"))
    retrieval = FakeRetrievalFacade()
    service = ChatApplicationService(
        lambda: FakeRuntime(FakeChatFacade(answer="ok"), retrieval),  # type: ignore[arg-type]
        RuntimeSettings(
            corpus_access_mode="tenant_shared",
            corpus_shared_tenant_id=shared_tenant_id,
        ),
        memory=memory,
    )

    await service.complete(
        "What does the release policy say?",
        tenant_id="ACME",
        principal_id="reader-1",
        options=ChatExecutionOptions(access=caller, session_id="session-1", user_id="reader-1"),
    )

    access = retrieval.request.access  # type: ignore[union-attr]
    assert access.scope == AccessScope(
        tenant_id=TenantId("ACME"),
        coverage=ScopeCoverage.PARTIAL,
        source_ids=frozenset({SOURCE}),
    )
    assert access.corpus_mode == "source_acl"
