"""The canary corpus is consistent with the read rule and the scope rules."""

from __future__ import annotations

import itertools

import pytest

from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import (
    DocumentVersionId,
    GrantId,
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
)
from harborrag_core.security import AccessScope, Grant, GrantRole, ResourceRef, ScopeCoverage
from harborrag_core.security.access_rules import (
    DocumentFacts,
    LocatedResources,
    Narrowing,
    in_scope,
    narrow,
    read_decision,
    scope_for,
)
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    TENANT_A,
    TENANT_B,
    TEST_TENANT_PREFIX,
    CanaryAdmin,
    CanaryDocument,
    CanaryGrant,
    CanaryKey,
    canary_document_id,
    canary_project_id,
    canary_source_id,
    canary_source_scope_id,
    canary_version_id,
    grant_target,
    is_test_tenant,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

CORPUS = CANARY_CORPUS


def grants_of(key: CanaryKey) -> list[Grant]:
    """Return the corpus grants that the key holds through its groups."""
    return [
        Grant(
            GrantId(f"gnt_{index}"),
            GroupId(grant.group_name),
            grant_target(CORPUS, grant),
            grant.role,
        )
        for index, grant in enumerate(CORPUS.grants)
        if grant.group_name in key.group_names
    ]


def active_facts(document: CanaryDocument) -> DocumentFacts:
    """Return the facts of a canary document at its latest version."""
    source = CORPUS.source(document.source_key)
    project = CORPUS.project(source.project_key)
    version = canary_version_id(document, document.superseded_versions + 1)
    return DocumentFacts(
        canary_document_id(document),
        SourceLabels(
            project.tenant_id,
            str(canary_project_id(project.key)),
            str(canary_source_id(source.key)),
        ),
        version,
    )


def key_scope(key: CanaryKey) -> AccessScope:
    """Return the access scope the key resolves to from its grants."""
    return scope_for(grants_of(key), TenantId(key.tenant_id))


def test_canary_corpus_covers_every_grant_shape() -> None:
    """The corpus has every grant shape, and a source that no grant reaches.

    The shapes are tenant, project and source grants.
    """
    grants = CORPUS.grants
    assert any(g.project_key is None and g.source_key is None for g in grants)
    assert any(g.project_key is not None and g.source_key is None for g in grants)
    assert any(g.source_key is not None for g in grants)
    ungranted = CORPUS.source("finance")
    assert all(g.source_key != ungranted.key for g in grants)
    assert all(g.project_key != ungranted.project_key for g in grants)


def test_canary_tokens_are_unique_one_per_source() -> None:
    """The six canary tokens are unique, each in exactly one document of its source."""
    tokens = [source.canary for source in CORPUS.sources]

    assert len(tokens) == len(set(tokens)) == len(CORPUS.sources) == 6
    for source in CORPUS.sources:
        texts = [d.text for d in CORPUS.documents if d.source_key == source.key]
        assert sum(source.canary in text for text in texts) == 1


def test_canary_tenants_use_reserved_prefix() -> None:
    """Canary tenants use the reserved test prefix, and other names do not count."""
    assert all(t.tenant_id.startswith(TEST_TENANT_PREFIX) for t in CORPUS.tenants)
    assert is_test_tenant("CANARY-TENANT-A")
    assert not is_test_tenant("CANARY-UNKNOWN")
    assert not is_test_tenant("acme")


def test_canary_people_use_example_domain() -> None:
    """Every canary person's email is on the example.com domain."""
    emails = [key.email for key in CORPUS.keys if key.email is not None]

    assert emails
    assert all(email.endswith("@example.com") for email in emails)


def admin_of(tenant_id: str) -> CanaryAdmin:
    """Return the corpus admin of ``tenant_id``."""
    return next(admin for admin in CORPUS.admins if admin.tenant_id == tenant_id)


def test_every_canary_tenant_has_exactly_one_admin() -> None:
    """Each canary tenant has one first admin for the reset to bootstrap, and only one.

    Mutants killed: a tenant left with no admin, so the reset cannot act in it; a second
    admin for one tenant, whose bootstrap the tenant's first admin makes a conflict.
    """
    admin_tenants = [admin.tenant_id for admin in CORPUS.admins]

    assert len(admin_tenants) == len(set(admin_tenants))
    assert set(admin_tenants) == {tenant.tenant_id for tenant in CORPUS.tenants}


def test_tenant_a_admin_is_the_corpus_acl_admin_holding_its_tenant_admin_grant() -> None:
    """The TENANT_A admin is the corpus key ``acl.admin`` in its one admin group.

    That group holds the tenant admin grant. The bootstrap then creates the corpus user,
    group and grant, and no second admin group.

    Mutants killed: a bootstrap group that differs from the corpus group, which leaves
    ``acl.admin`` in two groups; an admin email that differs from the key's, which makes the
    bootstrap create a second user.
    """
    admin = admin_of(TENANT_A)
    keys = {key.name: key for key in CORPUS.keys}

    assert admin.name in keys
    assert keys[admin.name].group_names == (admin.group_name,)
    assert keys[admin.name].email == admin.email
    assert CanaryGrant(admin.group_name, GrantRole.ADMIN, TENANT_A) in CORPUS.grants


def test_tenant_b_admin_stays_out_of_the_expected_table() -> None:
    """The TENANT-B admin is not a corpus key, so the six-key table is unchanged.

    Mutant killed: the admin added to ``keys``, which breaks the six-key leak matrix and the
    check that expected access follows from the grants.
    """
    admin = admin_of(TENANT_B)

    assert admin.name not in {key.name for key in CORPUS.keys}
    assert admin.name not in {expected.key_name for expected in CORPUS.expected}


def test_extra_source_tokens_are_outside_every_expected_set() -> None:
    """Extra sources stay out of the corpus sources, documents and expected access.

    Tests may add an extra source and the reset removes it, so the expected access is the
    same with or without one.

    Mutants killed: no extra source at all, which leaves the reset nothing to accept and
    remove; an extra source listed in ``sources`` or its documents in ``documents``, which
    every world would then load; its token in an expected set.
    """
    extra_tokens = {source.canary for source in CORPUS.extra_sources}
    extra_keys = {source.key for source in CORPUS.extra_sources}
    expected_tokens = set().union(*(e.must_find | e.never_find for e in CORPUS.expected))

    assert extra_tokens
    assert not extra_tokens & expected_tokens
    assert not extra_keys & {source.key for source in CORPUS.sources}
    assert not extra_keys & {document.source_key for document in CORPUS.documents}


def test_no_source_value_contains_another_sources() -> None:
    """No source's token, key, source ID or scope is a substring of another source's.

    Corpus and extra sources are compared together. Search tests match tokens by substring
    or by prefix, so each hit then counts for exactly one source.

    Mutant killed: the extra source's old overlapping values restored, key ``arch-extra``
    and token ``CANARY-ARCH-EXTRA``, so an extra-source hit passes for an arch hit.
    """
    sources = (*CORPUS.sources, *CORPUS.extra_sources)
    values = {
        "token": [source.canary for source in sources],
        "key": [source.key for source in sources],
        "source ID": [str(canary_source_id(source.key)) for source in sources],
        "scope": [canary_source_scope_id(source.key) for source in sources],
    }

    overlaps = {
        kind: [
            (inner, outer) for inner, outer in itertools.permutations(found, 2) if inner in outer
        ]
        for kind, found in values.items()
    }

    assert overlaps == dict.fromkeys(values, [])


def test_admin_emails_use_the_example_domain() -> None:
    """Every canary admin's email is on the example.com domain.

    Mutant killed: an admin email on a real domain, which the bootstrap would store as a
    real person's address.
    """
    emails = [admin.email for admin in CORPUS.admins]

    assert emails
    assert all(email.endswith("@example.com") for email in emails)


def test_employees_canary_document_has_one_superseded_version() -> None:
    """Only the EMPLOYEES canary document has a superseded version, with its documented ID."""
    superseded = {d.source_key: d.superseded_versions for d in CORPUS.documents if d.is_canary}

    assert superseded == {key: int(key == "employees") for key in superseded}
    document = next(d for d in CORPUS.documents if d.is_canary and d.source_key == "employees")
    assert canary_version_id(document, 1) == DocumentVersionId("ver_canary_employees_canary.md_1")


def test_expected_access_follows_from_grants_by_read_rule() -> None:
    """Each key's expected tokens are the ones its grants allow under the read rule."""
    all_tokens = frozenset(s.canary for s in CORPUS.sources)
    assert {e.key_name for e in CORPUS.expected} == {k.name for k in CORPUS.keys}
    for expected in CORPUS.expected:
        key = CORPUS.key(expected.key_name)
        grants = grants_of(key)
        allowed = frozenset(
            CORPUS.source(d.source_key).canary
            for d in CORPUS.documents
            if d.is_canary
            and read_decision(
                grants, active_facts(d), canary_version_id(d, d.superseded_versions + 1)
            ).allowed
        )
        assert allowed == expected.must_find
        assert expected.never_find == all_tokens - expected.must_find


def test_read_decision_agrees_with_in_scope() -> None:
    """For every key and document, the read decision agrees with the in-scope check."""
    for key in CORPUS.keys:
        grants = grants_of(key)
        scope = key_scope(key)
        for document in CORPUS.documents:
            facts = active_facts(document)
            version = canary_version_id(document, document.superseded_versions + 1)
            assert read_decision(grants, facts, version).allowed is in_scope(scope, facts.labels)


def _located() -> LocatedResources:
    return LocatedResources(
        projects={canary_project_id(p.key): TenantId(p.tenant_id) for p in CORPUS.projects},
        sources={
            canary_source_id(s.key): ResourceRef(
                TenantId(CORPUS.project(s.project_key).tenant_id),
                canary_project_id(s.project_key),
                canary_source_id(s.key),
            )
            for s in CORPUS.sources
        },
    )


def _narrowings() -> list[Narrowing]:
    projects = [canary_project_id(p.key) for p in CORPUS.projects]
    sources = [canary_source_id(s.key) for s in CORPUS.sources]
    result: list[Narrowing] = []
    for size in (1, 2):
        result += [
            Narrowing(project_ids=frozenset(c)) for c in itertools.combinations(projects, size)
        ]
        result += [
            Narrowing(source_ids=frozenset(c)) for c in itertools.combinations(sources, size)
        ]
    result += [
        Narrowing(project_ids=frozenset({p}), source_ids=frozenset({s}))
        for p, s in itertools.product(projects, sources)
    ]
    return result


def _covered(scope: AccessScope) -> tuple[set[ProjectId], set[SourceId]]:
    tenant_projects = {
        canary_project_id(p.key) for p in CORPUS.projects if p.tenant_id == scope.tenant_id
    }
    sources = {
        canary_source_id(s.key): canary_project_id(s.project_key)
        for s in CORPUS.sources
        if canary_project_id(s.project_key) in tenant_projects
    }
    if scope.coverage is ScopeCoverage.TENANT:
        return tenant_projects, set(sources)
    if scope.coverage is ScopeCoverage.NOTHING:
        return set(), set()
    covered_sources = {
        source_id
        for source_id, project_id in sources.items()
        if source_id in scope.source_ids or project_id in scope.project_ids
    }
    return set(scope.project_ids), covered_sources


def test_narrow_result_is_subset_of_scope() -> None:
    """Narrowing never returns a project or source outside the scope it narrows."""
    located = _located()
    for key in CORPUS.keys:
        scope = key_scope(key)
        projects, sources = _covered(scope)
        for narrowing in _narrowings():
            try:
                result = narrow(scope, narrowing, located)
            except HarborNotFoundError:
                continue
            assert result.tenant_id == scope.tenant_id
            assert set(result.project_ids) <= projects
            assert set(result.source_ids) <= sources
