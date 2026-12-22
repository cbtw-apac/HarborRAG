"""A key that names a tenant outside its grants is not found and reads nothing of it.

The app runs in the test's own event loop over the canary search world. acl.admin reads the
whole of TENANT-A and nothing of TENANT-B, and names TENANT-B through ``X-Tenant-Id``,
``?tenant_id`` or a body field of ``POST /v1/search``. No path may search, look up a resource
or read a document fact before the key check refuses the tenant.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app_test_access import NOT_FOUND, bearer, canary_admin, canary_client, envelope
from app_test_fixtures import MockAppService
from httpx import AsyncClient, Response

from harborrag_core.security.canary_corpus import CANARY_CORPUS, TENANT_B
from harborrag_runtime.testing.acl_world import CanarySearchWorld, canary_search_world

pytestmark = [
    pytest.mark.graybox,
    pytest.mark.acl,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

SEARCH_PATH = "/v1/search"
KEY_NAME = "acl.admin"
"""A TENANT-A key whose grants reach the whole of TENANT-A and nothing of TENANT-B.

A scope moved to TENANT-B would read all of TENANT-B, so the leak checks can fail.
"""
OWNER_KEY = "tenantb.user"
"""A TENANT-B key; its own search shows that the query finds TENANT-B's canaries."""
TENANT_B_PROJECTS = frozenset(
    project.key for project in CANARY_CORPUS.projects if project.tenant_id == TENANT_B
)
TENANT_B_CANARIES = frozenset(
    source.canary for source in CANARY_CORPUS.sources if source.project_key in TENANT_B_PROJECTS
)
"""Tokens found only in TENANT-B's documents."""
QUERY = " ".join(sorted(TENANT_B_CANARIES))
BODY_FIELD_REFUSAL = {
    "code": "validation_error",
    "message": "Request validation failed",
    "details": [{"field": "body", "issue": "unknown field"}],
}


@pytest_asyncio.fixture
async def world() -> AsyncIterator[CanarySearchWorld]:
    """Yield the canary search world on an embedded Qdrant."""
    async with canary_search_world() as opened:
        yield opened


@pytest_asyncio.fixture
async def client(world: CanarySearchWorld) -> AsyncIterator[AsyncClient]:
    """Yield a client of the app started over ``world``."""
    async with canary_client(world, MockAppService(), admin=canary_admin(world)) as opened:
        yield opened


async def _name_tenant_b(client: AsyncClient, world: CanarySearchWorld, how: str) -> Response:
    """Search as acl.admin, naming TENANT-B the way ``how`` says."""
    headers = bearer(world.keys[KEY_NAME])
    body: dict[str, Any] = {"query": QUERY}
    params: dict[str, str] = {}
    match how:
        case "header":
            headers["X-Tenant-Id"] = TENANT_B
        case "query":
            params["tenant_id"] = TENANT_B
        case "body_field":
            body["tenant_id"] = TENANT_B
        case _:
            raise AssertionError(how)
    return await client.post(SEARCH_PATH, json=body, headers=headers, params=params)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("how", "status", "error"),
    [
        ("header", 404, NOT_FOUND),
        ("query", 404, NOT_FOUND),
        ("body_field", 422, BODY_FIELD_REFUSAL),
    ],
)
async def test_a_cbtw_admin_naming_tenant_b_is_not_found_and_reads_no_tenant_b_data(
    client: AsyncClient,
    world: CanarySearchWorld,
    how: str,
    status: int,
    error: dict[str, object],
) -> None:
    """Naming another tenant answers one refusal before any search, lookup or fact read.

    tenantb.user's own search returns TENANT-B's canaries, so the query and the counters are
    live. The header and the query answer the not-found every unknown tenant gets. The body
    field is refused as an unknown field, because the tenant never comes from the body.

    Mutants killed: the requested tenant moved, with the caller's scope, into the access
    context unchecked at both the key check and the search use case, which returns TENANT-B
    passages to a TENANT-A admin and fails the leak checks first; ``extra="ignore"`` on the
    search body, which drops the field and searches TENANT-A as if nothing were named. Either
    check alone is pinned where it runs: the key check's by ``test_bypass_forged_tenant_*``,
    the use case's by ``test_app_service_search_refuses_a_tenant_outside_the_grants``.
    """
    owner = await client.post(
        SEARCH_PATH,
        json={"query": QUERY},
        headers=bearer(world.keys[OWNER_KEY]) | {"X-Tenant-Id": TENANT_B},
    )
    assert owner.status_code == 200
    assert [token for token in TENANT_B_CANARIES if token in owner.text]
    world.raw_calls.clear()
    world.embed_requests.clear()
    world.store.calls.clear()

    response = await _name_tenant_b(client, world, how)

    assert [token for token in TENANT_B_CANARIES if token in response.text] == []
    assert "TENANT-B" not in response.text
    assert world.raw_calls == []
    assert world.embed_requests == []
    assert (world.store.calls["locate"], world.store.calls["document_facts"]) == (0, 0)
    assert (response.status_code, envelope(response)) == (status, error)
