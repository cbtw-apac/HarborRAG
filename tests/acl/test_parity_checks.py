"""The parity suite's own checks and clean-up, each shown a world gone wrong.

The comparison is given hand-made answers. The clean-up tests change an in-process world,
so they never run on a stack: an answer is lost after the API applied the change, or an
earlier run ended before it cleaned up. Every key is synthetic, and a test never prints one.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial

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
from harborrag_core.security.canary_corpus import CANARY_CORPUS, canary_document_id

from . import test_http_mcp_parity as parity
from .parity_support import (
    HR_GROUP,
    ME_PATH,
    MIGRATED_GROUP,
    HttpRequest,
    IssuedServiceKey,
    McpAnswer,
    ParityScenario,
    ScenarioKind,
    Surfaces,
    TenantAdmin,
    bearer,
    hr_employees_kept,
    http_outcome,
    migrated_key,
    revoke_hr_employees,
)
from .parity_worlds import InProcessWorld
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
        assert await surfaces.past_ttl(partial(found, expected=False))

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
