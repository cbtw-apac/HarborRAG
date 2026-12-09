"""The runtime retrieval facade checks requests with the retrieval service's access service."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harborrag_core.security.access_rules import Action, Narrowing
from harborrag_core.security.canary_corpus import CANARY_CORPUS, PROJECT_A, canary_project_id
from harborrag_core.security.grants import CallerAccess
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import AccessRequest, AccessService, AccessServiceOptions
from harborrag_runtime.retrieval.facades import RetrievalFacade

pytestmark = [pytest.mark.unit, pytest.mark.acl]


async def _caller(store: InMemoryAccessStore, name: str) -> CallerAccess:
    """Return the access of the canary user ``name``, as ``context_for_key`` builds it."""
    loaded = await store.load_key(store.key_id(name))
    assert loaded is not None
    return CallerAccess(
        caller=loaded.caller,
        key_id=loaded.key_id,
        group_ids=loaded.group_ids,
        grants=loaded.grants,
        key_expires_at=loaded.expires_at,
    )


@pytest.mark.asyncio
async def test_facade_check_request_uses_the_retrieval_service_access() -> None:
    """``check_request`` answers with the retrieval service's own access service."""
    store, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS)
    access = AccessService(store, AccessServiceOptions(environment="dev"))
    owner = SimpleNamespace(
        _retrieval_service=AsyncMock(return_value=SimpleNamespace(access_service=access))
    )
    caller = await _caller(store, "hr.user")
    request = AccessRequest(
        Action.SEARCH, narrowing=Narrowing(project_ids=frozenset({canary_project_id(PROJECT_A)}))
    )

    context = await RetrievalFacade(owner).check_request(caller, request)

    owner._retrieval_service.assert_awaited_once()
    assert context == await access.check_request(caller, request)
