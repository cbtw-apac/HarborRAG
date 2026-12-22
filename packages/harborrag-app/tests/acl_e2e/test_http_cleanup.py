"""Exercise demo cleanup when a real admin write commits but its response fails.

Only the disposable in-process world receives these faults. HTTPX response hooks run
after the app has finished the write and before the test receives the result.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import httpx
import pytest
import test_http_demo_checklist as demo
from e2e_in_process import in_process_stores
from e2e_target import E2eTarget, list_items

from harborrag_core.security.canary_corpus import TENANT_A

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.acl,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.xdist_group("acl_postgres"),
]


@contextmanager
def failed_response(
    admin: httpx.AsyncClient, method: str, suffix: str, *, disconnect: bool
) -> Iterator[None]:
    """Interrupt one successful write or change only its status code."""
    intercepted = False

    async def intercept(response: httpx.Response) -> None:
        """Lose each successful matching response the API committed, or turn its status to 200."""
        nonlocal intercepted
        request = response.request
        if request.method == method and request.url.path.endswith(suffix) and response.is_success:
            intercepted = True
            if disconnect:
                raise httpx.ReadError("lost committed response", request=request)
            response.status_code = 200

    hooks = admin.event_hooks["response"]
    hooks.append(intercept)
    try:
        yield
    finally:
        hooks.remove(intercept)
    assert intercepted, "the intended write never succeeded"


async def _access_state(admin: httpx.AsyncClient) -> dict[str, set[str]]:
    """Collect group, grant and active key IDs without retrieving any secret."""
    return {
        "groups": {item["group_id"] for item in await list_items(admin, "groups")},
        "grants": {item["grant_id"] for item in await list_items(admin, "grants")},
        "keys": {
            item["key_id"] for item in await list_items(admin, "keys") if not item["revoked_at"]
        },
    }


@pytest.mark.parametrize("collection", ["groups", "members", "grants", "keys"])
@pytest.mark.parametrize("disconnect", [True, False], ids=["lost-response", "wrong-status"])
async def test_demo_rolls_back_committed_creations(
    target: E2eTarget, collection: str, disconnect: bool
) -> None:
    """A broken creation response must leave no group, grant, membership or active key."""
    in_process_stores(target)
    admin = target.client(TENANT_A)
    before = await _access_state(admin)
    with failed_response(admin, "POST", f"/{collection}", disconnect=disconnect):
        with pytest.raises(httpx.ReadError if disconnect else AssertionError):
            await demo.test_demo_admin_api_creates_people_groups_grants_keys(target)
    assert await _access_state(admin) == before


async def test_lost_key_response_leaves_no_active_key(target: E2eTarget) -> None:
    """Recover the issued key by its owner and run-specific name when its ID was lost."""
    in_process_stores(target)
    admin = target.client(TENANT_A)
    before = await _access_state(admin)
    with failed_response(admin, "POST", "/keys", disconnect=True):
        with pytest.raises(httpx.ReadError, match="lost committed response"):
            await demo.test_demo_revoked_key_401_within_ttl(target)
    assert await _access_state(admin) == before


async def test_cleanup_repeats_a_successful_key_revocation(target: E2eTarget) -> None:
    """Verify the idempotent cleanup runs even after the first DELETE reports 204."""
    in_process_stores(target)
    admin = target.client(TENANT_A)
    revoked: list[str] = []

    async def record(response: httpx.Response) -> None:
        """Record the path of each DELETE the API answered 204."""
        request = response.request
        if request.method == "DELETE" and response.status_code == httpx.codes.NO_CONTENT:
            revoked.append(request.url.path)

    hooks = admin.event_hooks["response"]
    hooks.append(record)
    try:
        await demo.test_demo_revoked_key_401_within_ttl(target)
    finally:
        hooks.remove(record)
    assert len(revoked) == 2
    assert revoked[0] == revoked[1]


@pytest.mark.parametrize("disconnect", [True, False], ids=["lost-response", "wrong-status"])
async def test_grant_restored_after_uncertain_delete(target: E2eTarget, disconnect: bool) -> None:
    """Restore the actual HR grant even if the DELETE response was lost or mislabeled."""
    in_process_stores(target)
    admin = target.client(TENANT_A)
    original = await demo._hr_employees_grant_id(target)
    assert original is not None
    with failed_response(admin, "DELETE", f"/grants/{original}", disconnect=disconnect):
        with pytest.raises(httpx.ReadError if disconnect else AssertionError):
            await demo.test_demo_revoke_hr_employees_grant_drops_employees_within_ttl_no_reembed_one_audit_row(
                target
            )
    restored = await demo._hr_employees_grant_id(target)
    assert restored is not None and restored != original
    assert await demo._finds_employees(target, expected=True)()


async def test_restoring_an_intact_grant_is_a_no_op(target: E2eTarget) -> None:
    """A DELETE that never committed must not cause a duplicate grant or audit row."""
    in_process_stores(target)
    original = await demo._hr_employees_grant_id(target)
    assert original is not None
    before = await target.audit_count()
    await demo._regrant_hr_employees(target)
    assert await demo._hr_employees_grant_id(target) == original
    assert await target.audit_count() == before
