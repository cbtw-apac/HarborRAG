"""The parity suite's own checks and clean-up, each shown a world gone wrong.

The comparison is given hand-made answers. The clean-up tests change an in-process world,
so they never run on a stack: an answer is lost after the API applied the change, or an
earlier run ended before it cleaned up. Every key is synthetic, and a test never prints one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    UNAVAILABLE_MESSAGE,
)
from harborrag_app.operations.errors import error_body
from harborrag_core.contracts.access import AccessOutcome
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborError,
)
from harborrag_core.security.canary_corpus import CANARY_CORPUS, PROJECT_A, canary_document_id

from . import parity_worlds
from . import test_http_mcp_parity as parity
from .parity_support import (
    ADMIN_GRANTS,
    ADMIN_GROUPS,
    HR_GROUP,
    ME_PATH,
    MIGRATED_GROUP,
    HttpRequest,
    IssuedServiceKey,
    McpAnswer,
    McpEndpoint,
    ParityScenario,
    ScenarioKind,
    Served,
    Surfaces,
    TenantAdmin,
    bearer,
    hr_employees_kept,
    http_outcome,
    migrated_key,
    revoke_hr_employees,
)
from .parity_worlds import InProcessWorld, StackConfig, StackSurfaces
from .test_http_mcp_parity_changes import HR_USER, _employees_found

pytestmark = pytest.mark.acl

OWN_DOCUMENT, FOREIGN_NOTE = (
    str(
        next(
            canary_document_id(document)
            for document in CANARY_CORPUS.documents
            if document.source_key == source_key and document.is_canary is canary
        )
    )
    for source_key, canary in (("tech", True), ("employees", False))
)
"""A document eng.user finds, and a note of a source outside its grants, which has no canary."""


class _AnswerLost(Exception):
    """The API applied a change and its answer never arrived."""


class _LosesRevocations(TenantAdmin):
    """A tenant admin whose grant revocations take effect, but lose their answer."""

    async def revoke_grant(self, grant_id: str) -> None:
        """Revoke a grant, then fail as if the connection broke."""
        await super().revoke_grant(grant_id)
        raise _AnswerLost


class _LosesNewKeys(TenantAdmin):
    """A tenant admin whose new keys exist, but whose IDs and secrets nobody learns."""

    async def issue_service_key(self, group_id: str, name: str) -> IssuedServiceKey:
        """Issue a key, then fail as if the connection broke."""
        await super().issue_service_key(group_id, name)
        raise _AnswerLost


def _cell(*, http_note: str = "", mcp_text: str = "") -> parity._Cell:
    """Return eng.user's search that found one document, with further text in an answer."""
    return parity._Cell(
        "eng.user",
        ParityScenario(ScenarioKind.NARROW, source_key="tech"),
        httpx.Response(
            200, json={"items": [{"document_id": OWN_DOCUMENT}], "diagnostics": http_note}
        ),
        McpAnswer(
            texts=(f"1 result: {OWN_DOCUMENT}", mcp_text),
            is_error=False,
            structured={"results": [{"metadata": {"document_id": OWN_DOCUMENT}}]},
        ),
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("further", "surfaces"),
    [
        ({}, []),
        ({"mcp_text": f"see also {FOREIGN_NOTE}"}, ["MCP"]),
        ({"http_note": FOREIGN_NOTE}, ["HTTP"]),
        ({"mcp_text": f"document:{'0' * 64}"}, ["MCP"]),
    ],
    ids=["clean", "mcp-text-block", "http-field", "ingested-id"],
)
def test_parity_check_reads_the_whole_answer(
    further: Mapping[str, str], surfaces: list[str]
) -> None:
    """A document named outside the results is reported, on the surface that names it.

    Kills the mutant that compares the listed results only: a note holds no canary token,
    so a further text block could name one of a source the key cannot read.
    """
    assert parity._differences(_cell(**further)) == [
        f"eng.user narrow:tech: {surface} names a document outside its results"
        for surface in surfaces
    ]


def _refused(status: int, code: str, message: str) -> httpx.Response:
    """Return an API refusal with ``status`` whose error envelope holds the code and message."""
    return httpx.Response(status, json={"error": {"code": code, "message": message}})


@pytest.mark.unit
@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (HarborAuthError("the role is too low", forbidden=True), AccessOutcome.FORBIDDEN),
        (
            HarborAuthorizationUnavailableError(UNAVAILABLE_MESSAGE),
            AccessOutcome.UNAVAILABLE,
        ),
    ],
    ids=["role", "permission-store"],
)
def test_http_outcome_reads_an_access_refusal_from_the_api_s_envelope(
    error: HarborError, outcome: AccessOutcome
) -> None:
    """A role refusal is forbidden and an unreadable permission store is unavailable."""
    body = error_body(error)
    assert http_outcome(_refused(body.status, body.code, body.message)) is outcome


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        (403, "closed_under_acl", "closed"),
        (403, "graph_search_closed", "closed"),
        (503, "llm_unavailable", "the chat model is unavailable"),
        (503, "not_ready", "starting"),
        (503, "dependency_unavailable", "the embedding model is unavailable"),
        (503, "dependency_unavailable", "qdrant is unavailable"),
    ],
)
def test_http_outcome_rejects_a_refusal_that_no_access_check_made(
    status: int, code: str, message: str
) -> None:
    """A closed feature, a lost model or store, or a starting API is no access refusal.

    Kills the mutants that read the status alone, or the status and the code: a search whose
    embedding model or Qdrant is down answers with the permission outage's status and code,
    and would pass for the outage a test expects.
    """
    with pytest.raises(AssertionError, match=f"{code}: {message}"):
        http_outcome(_refused(status, code, message))


EMPLOYEES_IDS = SimpleNamespace(
    project_ids={PROJECT_A: "prj_a"}, source_ids={"employees": "src_employees"}
)
"""The two IDs the HR grant's helpers read."""
HR_ROW = {"group_id": "grp_hr", "name": HR_GROUP}
EMPLOYEES_ROW = {"grant_id": "gnt_employees", "source_id": "src_employees"}


def _listing_admin(
    *, groups: Sequence[Mapping[str, str]], grants: Sequence[Mapping[str, str]] = ()
) -> TenantAdmin:
    """Return a tenant admin whose API lists only these groups and grants, and changes nothing."""
    listed = {ADMIN_GROUPS: list(groups), ADMIN_GRANTS: list(grants)}

    def answer(request: httpx.Request) -> httpx.Response:
        """Answer one page of the listing the path names."""
        return httpx.Response(200, json={"items": listed[request.url.path], "next_cursor": None})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://test")
    return TenantAdmin(Served(client, Mock(spec=McpEndpoint)), "synthetic")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_missing_group_is_named() -> None:
    """A tenant without the group fails with its name and how to bring it back.

    Mutant killed: a search that runs out of groups inside the coroutine, which fails as
    "coroutine raised StopIteration" and names nothing.
    """
    admin = _listing_admin(groups=[{"group_id": "grp_other", "name": "Other"}])

    with pytest.raises(AssertionError, match=f"no group {HR_GROUP}; .*canary-reset"):
        await admin.group_id(HR_GROUP)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("held", [0, 2])
async def test_revoking_the_hr_grant_names_it_unless_hr_holds_exactly_one(held: int) -> None:
    """HR without its EMPLOYEES grant, or with two, fails with the grant and how to recover.

    Mutant killed: the one grant unpacked from the list, which fails as a wrong number of
    values.
    """
    admin = _listing_admin(groups=[HR_ROW], grants=[EMPLOYEES_ROW] * held)

    with pytest.raises(
        AssertionError, match=f"{HR_GROUP} group holds {held} grants on .*EMPLOYEES.*canary-reset"
    ):
        await revoke_hr_employees(admin, EMPLOYEES_IDS)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_give_back_of_the_hr_grant_keeps_the_blocks_own_failure() -> None:
    """The block's failure is raised, and the grant that did not come back is a note on it.

    Mutant killed: a give-back in ``finally``, whose own failure is raised in place of what
    the test found.
    """
    admin = _listing_admin(groups=[HR_ROW], grants=[EMPLOYEES_ROW])
    back = AsyncMock(side_effect=[None, AssertionError("HR did not find EMPLOYEES again")])
    surfaces = Mock(spec=StackSurfaces, past_ttl=back, **vars(EMPLOYEES_IDS))

    with pytest.raises(_AnswerLost) as failure:
        async with hr_employees_kept(admin, surfaces, AsyncMock(return_value=True)):
            raise _AnswerLost

    (note,) = failure.value.__notes__
    assert "AssertionError: HR did not find EMPLOYEES again" in note
    assert "canary-reset" in note


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(("settles_at", "waited"), [(0, 0), (60, 60), (None, 66)])
async def test_a_stack_is_given_the_longest_cache_time_to_settle(
    monkeypatch: pytest.MonkeyPatch, settles_at: int | None, waited: int
) -> None:
    """A stack's change is waited for until it shows, up to 60 seconds and a margin of five.

    A change that never shows fails with both times.

    Mutants killed: a wait that always takes the whole time, and one shorter than the 60
    seconds a stack may cache a key.
    """
    now = 0.0

    async def sleep(seconds: float) -> None:
        """Move the clock instead of waiting."""
        nonlocal now
        now += seconds

    async def settled() -> bool:
        """Tell whether the change shows yet."""
        return settles_at is not None and now >= settles_at

    monkeypatch.setattr(parity_worlds, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(parity_worlds, "asyncio", SimpleNamespace(sleep=sleep))
    stack = StackSurfaces(Mock(spec=StackConfig))

    if settles_at is None:
        with pytest.raises(AssertionError, match="the change .* 0:01:00 .* 0:00:05"):
            await stack.past_ttl(settled, what="the change")
    else:
        await stack.past_ttl(settled, what="the change")

    assert now == waited


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_change_first_seen_after_the_wait_is_over_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow answer that shows the change past the 65 seconds does not count as in time.

    Mutant killed: the time checked only after an answer without the change, which lets a
    probe sent just before the end pass whenever its answer comes.
    """
    now = 0.0

    async def settled() -> bool:
        """Answer 67 seconds later, with the change."""
        nonlocal now
        now += 67
        return True

    monkeypatch.setattr(parity_worlds, "time", SimpleNamespace(monotonic=lambda: now))

    with pytest.raises(AssertionError, match="the change did not happen within"):
        await StackSurfaces(Mock(spec=StackConfig)).past_ttl(settled, what="the change")


@pytest.mark.asyncio
async def test_hr_grant_is_given_back_when_its_revocation_loses_the_answer(
    surfaces: Surfaces, world: InProcessWorld
) -> None:
    """Kills the mutant that restores only after a revocation that answered.

    The next run would then find no grant to revoke, and every other test of the stack
    fewer documents than the corpus expects.
    """
    del world
    async with surfaces.serve() as served:
        admin = TenantAdmin(served, surfaces.admin_key)
        found = partial(_employees_found, served, bearer(surfaces.keys[HR_USER]), expected=True)
        before = await _hr_targets(admin)

        with pytest.raises(_AnswerLost):
            async with hr_employees_kept(admin, surfaces, found):
                await revoke_hr_employees(_LosesRevocations(served, surfaces.admin_key), surfaces)

        assert await _hr_targets(admin) == before
        assert await found()


@pytest.mark.asyncio
async def test_hr_grant_an_interrupted_run_left_missing_is_found_again_before_the_block(
    surfaces: Surfaces, world: InProcessWorld
) -> None:
    """Kills the mutants that trust the grant to be there, or that give it back and go on.

    Both surfaces still hold the access they read without the grant, so the second would
    run the block, or the next test, on that.
    """
    del world
    async with surfaces.serve() as served:
        admin = TenantAdmin(served, surfaces.admin_key)
        found = partial(_employees_found, served, bearer(surfaces.keys[HR_USER]))
        await revoke_hr_employees(admin, surfaces)
        await surfaces.past_ttl(partial(found, expected=False), what="HR losing EMPLOYEES")

        async with hr_employees_kept(admin, surfaces, partial(found, expected=True)):
            assert await found(expected=True)


async def _hr_targets(admin: TenantAdmin) -> list[str]:
    """Return what each grant of the HR group names, once per grant."""
    grants = await admin.grants(await admin.group_id(HR_GROUP))
    return sorted(
        repr((grant["project_id"], grant["source_id"], grant["role"])) for grant in grants
    )


@pytest.mark.asyncio
async def test_migrated_key_revokes_what_an_interrupted_run_left(
    surfaces: Surfaces, world: InProcessWorld
) -> None:
    """The group's leftover key is refused before the group reads the tenant again.

    A key of the group that this helper did not name is not its own, so it stays.

    Kills the mutants: only the leftover grant revoked, so the leftover key reads the tenant
    whole through the new one; and every key of the group revoked.
    """
    del world
    async with surfaces.serve() as served:
        admin = TenantAdmin(served, surfaces.admin_key)
        group_id = await admin.group_id_or_new(MIGRATED_GROUP)
        await admin.grant(group_id, {})
        leftover = await admin.issue_service_key(group_id, f"{MIGRATED_GROUP}-0a1b2c3d")
        other = await admin.issue_service_key(group_id, "someone-else")

        async with migrated_key(admin) as raw_key:
            reached = [
                http_outcome(await served.http(bearer(key), HttpRequest("GET", ME_PATH)))
                for key in (raw_key, leftover.secret)
            ]

        assert reached == [AccessOutcome.ALLOWED, AccessOutcome.UNAUTHENTICATED]
        assert [key["key_id"] for key in await admin.live_keys(group_id)] == [other.key_id]
        assert await admin.grants(group_id) == []


@pytest.mark.asyncio
async def test_migrated_key_is_revoked_when_its_creation_loses_the_answer(
    surfaces: Surfaces, world: InProcessWorld
) -> None:
    """Kills the mutant that revokes only the key whose ID it was told."""
    del world
    async with surfaces.serve() as served:
        admin = TenantAdmin(served, surfaces.admin_key)
        group_id = await admin.group_id_or_new(MIGRATED_GROUP)

        with pytest.raises(_AnswerLost):
            async with migrated_key(_LosesNewKeys(served, surfaces.admin_key)):
                pytest.fail("no key was handed over")

        assert await admin.live_keys(group_id) == []
        assert await admin.grants(group_id) == []
