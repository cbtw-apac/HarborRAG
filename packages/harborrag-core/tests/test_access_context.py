"""Access values hold no shared-tenant mode, and ``*`` never names a tenant."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from harborrag_core.domain.validation import (
    MAX_TENANT_ID_LENGTH,
    TENANT_ID_CHARACTER_MESSAGE,
    require_tenant_id,
)
from harborrag_core.retrieval import GraphAccessScope
from harborrag_core.retrieval.graph import GraphDocumentAccess
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessContext, AccessScope
from harborrag_core.storage.namespace import tenant_namespace

pytestmark = [pytest.mark.unit, pytest.mark.acl]

REMOVED_MODE = {"corpus_mode": "tenant_shared"}
"""The keyword an SDK caller once passed to read every published document of its tenant."""


def test_access_context_refuses_a_corpus_mode() -> None:
    """A caller can no longer ask for the shared-tenant corpus.

    Mutant killed: ``AccessContext.corpus_mode`` kept, which lets an SDK caller read every
    published document of its tenant whatever its scope says.
    """
    with pytest.raises(ValidationError) as raised:
        AccessContext(principal_id="p", tenant_id=TenantId("t"), **REMOVED_MODE)

    assert [(error["type"], error["loc"]) for error in raised.value.errors()] == [
        ("extra_forbidden", ("corpus_mode",))
    ]


def test_graph_access_scope_refuses_a_tenant_shared_flag() -> None:
    """A graph read can no longer run over a whole tenant without an allowlist.

    Mutant killed: ``GraphAccessScope.tenant_shared`` kept, which a graph store would read
    as every document of the tenant.
    """
    with pytest.raises(ValidationError) as raised:
        GraphAccessScope(**{"tenant_shared": True})

    assert [(error["type"], error["loc"]) for error in raised.value.errors()] == [
        ("extra_forbidden", ("tenant_shared",))
    ]


@pytest.mark.parametrize(
    ("scope", "visible"),
    [
        (GraphAccessScope(), False),
        (GraphAccessScope(document_ids=("doc-1",)), True),
        (
            GraphAccessScope(
                source_scope_ids=("scope-1",),
                document_access=GraphDocumentAccess.BY_SOURCE_SCOPE,
            ),
            True,
        ),
    ],
    ids=["empty", "documents", "source_scopes"],
)
def test_tenant_records_are_visible_only_to_a_scope_with_an_allowlist(
    scope: GraphAccessScope, *, visible: bool
) -> None:
    """A tenant-owned graph record is visible only to a caller who may read something.

    Mutant killed: ``tenant_visible`` left true for an empty scope, the old shared term made
    constant, which shows tenant-wide nodes to a caller who may read nothing.
    """
    assert scope.tenant_visible is visible


@pytest.mark.parametrize(
    ("tenant_id", "message"),
    [
        ("*", "tenant_id must name one tenant, not *"),
        ("t" * (MAX_TENANT_ID_LENGTH + 1), "tenant_id must be at most 128 characters"),
    ],
    ids=["wildcard", "too_long"],
)
def test_require_tenant_id_refuses_a_wildcard_or_an_over_long_id(
    tenant_id: str, message: str
) -> None:
    """``*`` and an ID longer than every tenant column are not tenants.

    Mutants killed: ``*`` accepted, which once read as every tenant; the length cap dropped,
    which lets a tenant ID through that no tenant column can hold.
    """
    with pytest.raises(ValueError) as raised:
        require_tenant_id(tenant_id)

    assert str(raised.value) == message


@pytest.mark.parametrize(
    ("tenant_id", "message"),
    [
        ("*", "tenant_id must name one tenant, not *"),
        ("t" * (MAX_TENANT_ID_LENGTH + 1), "tenant_id must be at most 128 characters"),
        (" acme ", TENANT_ID_CHARACTER_MESSAGE),
        ("acme\u200b", TENANT_ID_CHARACTER_MESSAGE),
    ],
    ids=["wildcard", "too_long", "padded", "zero_width_space"],
)
def test_access_values_refuse_a_tenant_that_no_tenant_record_accepts(
    tenant_id: str, message: str
) -> None:
    """An SDK caller cannot build an access context or a scope for an ID no record accepts.

    The read then fails on the tenant rule before any store call, not on a store's own
    naming rule, which a later store might not have.

    Mutants killed: the tenant check dropped from ``AccessContext``; the tenant check
    dropped from ``AccessScope``; the check run after the ID type strips it, which turns a
    padded tenant into the one it prints like.
    """
    with pytest.raises(ValidationError) as context_refused:
        AccessContext(principal_id="p", tenant_id=TenantId(tenant_id))
    with pytest.raises(ValidationError) as scope_refused:
        AccessScope.whole_tenant(TenantId(tenant_id))

    for refused in (context_refused, scope_refused):
        assert [(error["loc"], error["msg"]) for error in refused.value.errors()] == [
            (("tenant_id",), f"Value error, {message}")
        ]


def test_require_tenant_id_accepts_an_id_as_long_as_the_cap() -> None:
    """Mutant killed: an off-by-one cap that refuses a 128-character tenant ID."""
    require_tenant_id("t" * MAX_TENANT_ID_LENGTH)


def test_the_wildcard_cannot_name_a_tenant_that_holds_data() -> None:
    """Mutant killed: a storage namespace built for ``*``, which no tenant may own."""
    with pytest.raises(ValueError):
        tenant_namespace("*")
