"""The read rule, the action rule, scope building and narrowing."""

from __future__ import annotations

import itertools

import pytest

from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import (
    DocumentId,
    DocumentVersionId,
    GrantId,
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
)
from harborrag_core.security import (
    AccessScope,
    Grant,
    GrantRole,
    ResourceRef,
    ScopeCoverage,
)
from harborrag_core.security.access_rules import (
    Action,
    ActionOutcome,
    DenyReason,
    DocumentFacts,
    LocatedResources,
    Narrowing,
    action_outcome,
    in_scope,
    narrow,
    read_decision,
    required_role,
    scope_for,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("CANARY-TENANT-A")
OTHER_TENANT = TenantId("CANARY-TENANT-B")
PRJ_A = ProjectId("prj_a")
PRJ_B = ProjectId("prj_b")
SRC_EMPLOYEES = SourceId("src_employees")
SRC_RECRUITING = SourceId("src_recruiting")
SRC_OTHER = SourceId("src_other")
GROUP = GroupId("grp_hr")
DOCUMENT = DocumentId("doc_1")
ACTIVE_VERSION = DocumentVersionId("ver_1")
OLD_VERSION = DocumentVersionId("ver_0")


def make_grant(
    target: ResourceRef, role: GrantRole = GrantRole.READER, grant_id: str = "gnt_1"
) -> Grant:
    """Build a reader grant of the test group on the given target."""
    return Grant(GrantId(grant_id), GROUP, target, role)


def make_facts(
    tenant: str = TENANT,
    project: str = PRJ_A,
    source: str = SRC_EMPLOYEES,
    active: DocumentVersionId | None = ACTIVE_VERSION,
) -> DocumentFacts:
    """Build the facts of the test document, with the labels and active version overridable."""
    return DocumentFacts(DOCUMENT, SourceLabels(tenant, project, source), active)


DIMENSIONS = itertools.product(
    ("same", "other"),
    ("all", "tenant", "project", "source", "none"),
    (True, False),
    tuple(GrantRole),
    ("active", "superseded", "unknown"),
)


def expected_allowed(tenant: str, level: str, version: str, *, matches: bool) -> bool:
    """Return whether a read should be allowed for the case, by an independent statement of the rule."""
    if version != "active" or level == "none":
        return False
    if level == "all":
        return True
    return tenant == "same" and (level == "tenant" or matches)


def build_case(
    tenant: str, level: str, *, matches: bool, role: GrantRole, version: str
) -> tuple[list[Grant], DocumentFacts | None, DocumentVersionId]:
    """Build the grants, document facts and version for one combination of the truth table."""
    doc_tenant = TENANT if tenant == "same" else OTHER_TENANT
    project = PRJ_A if matches else PRJ_B
    source = SRC_EMPLOYEES if matches else SRC_OTHER
    targets = {
        "all": ResourceRef(TENANT, all_tenants=True),
        "tenant": ResourceRef(TENANT),
        "project": ResourceRef(TENANT, project),
        "source": ResourceRef(TENANT, project, source),
    }
    grants = [make_grant(targets[level], role)] if level != "none" else []
    if version == "unknown":
        return grants, None, ACTIVE_VERSION
    active = ACTIVE_VERSION if version == "active" else OLD_VERSION
    facts = make_facts(doc_tenant, PRJ_A, SRC_EMPLOYEES, active)
    return grants, facts, ACTIVE_VERSION


@pytest.mark.parametrize(("tenant", "level", "matches", "role", "version"), list(DIMENSIONS))
def test_read_decision_truth_table(
    tenant: str, level: str, *, matches: bool, role: GrantRole, version: str
) -> None:
    """A read is allowed only for the active version under a covering grant in its tenant."""
    grants, facts, version_id = build_case(
        tenant, level, matches=matches, role=role, version=version
    )

    decision = read_decision(grants, facts, version_id)

    assert decision.allowed is expected_allowed(tenant, level, version, matches=matches)


def test_read_decision_names_most_specific_grant() -> None:
    """When several grants cover a document, the decision names the most specific one."""
    grants = [
        make_grant(ResourceRef(TENANT), grant_id="gnt_1"),
        make_grant(ResourceRef(TENANT, PRJ_A), grant_id="gnt_2"),
        make_grant(ResourceRef(TENANT, PRJ_A, SRC_EMPLOYEES), grant_id="gnt_3"),
    ]

    decision = read_decision(grants, make_facts(), ACTIVE_VERSION)

    assert decision.grant_id == GrantId("gnt_3")
    assert decision.reason is None


def test_read_decision_ties_go_to_lowest_grant_id() -> None:
    """When two grants cover equally, the decision names the lower grant ID."""
    grants = [
        make_grant(ResourceRef(TENANT), grant_id="gnt_9"),
        make_grant(ResourceRef(TENANT), grant_id="gnt_2"),
    ]

    assert read_decision(grants, make_facts(), ACTIVE_VERSION).grant_id == GrantId("gnt_2")


def test_read_decision_reports_deny_reasons() -> None:
    """A denied read reports unknown document, not-active version or no covering grant."""
    grants = [make_grant(ResourceRef(TENANT))]

    assert read_decision(grants, None, ACTIVE_VERSION).reason is DenyReason.UNKNOWN_DOCUMENT
    assert (
        read_decision(grants, make_facts(active=OLD_VERSION), ACTIVE_VERSION).reason
        is DenyReason.NOT_ACTIVE
    )
    assert read_decision([], make_facts(), ACTIVE_VERSION).reason is DenyReason.NO_COVERING_GRANT


@pytest.mark.parametrize("asked", [ACTIVE_VERSION, OLD_VERSION])
def test_read_decision_hides_version_state_without_a_covering_grant(
    asked: DocumentVersionId,
) -> None:
    grants = [make_grant(ResourceRef(TENANT, PRJ_A, SRC_OTHER))]

    decision = read_decision(grants, make_facts(), asked)

    assert decision.reason is DenyReason.NO_COVERING_GRANT


def test_read_decision_source_grant_does_not_cover_sibling_source() -> None:
    """A grant on one source does not cover another source of the same project."""
    grants = [make_grant(ResourceRef(TENANT, PRJ_A, SRC_EMPLOYEES))]
    facts = make_facts(project=PRJ_A, source=SRC_OTHER)

    decision = read_decision(grants, facts, ACTIVE_VERSION)

    assert decision.allowed is False
    assert decision.reason is DenyReason.NO_COVERING_GRANT


def test_read_decision_other_tenant_grant_never_allows() -> None:
    """A grant on another tenant never allows a read."""
    grants = [make_grant(ResourceRef(OTHER_TENANT))]

    assert read_decision(grants, make_facts(), ACTIVE_VERSION).allowed is False


def test_project_grant_covers_source_added_later() -> None:
    """A project grant covers a source added to the project after the grant was made."""
    grants = [make_grant(ResourceRef(TENANT, ProjectId("internal-eng")))]
    facts = make_facts(project="internal-eng", source="src_new")

    assert read_decision(grants, facts, ACTIVE_VERSION).allowed is True


def test_reader_grant_manage_access_forbidden() -> None:
    """A reader grant on the tenant is forbidden from managing access."""
    grants = [make_grant(ResourceRef(TENANT))]

    outcome = action_outcome(grants, Action.MANAGE_ACCESS, ResourceRef(TENANT))

    assert outcome is ActionOutcome.FORBIDDEN


def test_reader_grant_search_allowed() -> None:
    """A reader grant on a project allows searching a source inside it."""
    grants = [make_grant(ResourceRef(TENANT, PRJ_A))]

    outcome = action_outcome(grants, Action.SEARCH, ResourceRef(TENANT, PRJ_A, SRC_EMPLOYEES))

    assert outcome is ActionOutcome.ALLOWED


def test_no_reaching_grant_not_found() -> None:
    """A caller whose only grant is in another tenant gets not found for managing this tenant."""
    grants = [make_grant(ResourceRef(OTHER_TENANT), GrantRole.ADMIN)]

    outcome = action_outcome(grants, Action.MANAGE_ACCESS, ResourceRef(TENANT))

    assert outcome is ActionOutcome.NOT_FOUND


def test_project_admin_on_tenant_action_forbidden() -> None:
    """A project admin is forbidden from a tenant-level action such as managing settings."""
    grants = [make_grant(ResourceRef(TENANT, PRJ_A), GrantRole.ADMIN)]

    outcome = action_outcome(grants, Action.MANAGE_SETTINGS, ResourceRef(TENANT))

    assert outcome is ActionOutcome.FORBIDDEN


def test_ingestor_grant_runs_ingestion_on_covered_source() -> None:
    """An ingestor grant on a project allows running ingestion on a source inside it."""
    grants = [make_grant(ResourceRef(TENANT, PRJ_A), GrantRole.INGESTOR)]

    outcome = action_outcome(
        grants, Action.RUN_INGESTION, ResourceRef(TENANT, PRJ_A, SRC_EMPLOYEES)
    )

    assert outcome is ActionOutcome.ALLOWED


@pytest.mark.parametrize(
    ("action", "role"),
    [
        (Action.SEARCH, GrantRole.READER),
        (Action.READ_DOCUMENT, GrantRole.READER),
        (Action.RUN_INGESTION, GrantRole.INGESTOR),
        (Action.VIEW_SOURCES, GrantRole.INGESTOR),
        (Action.MANAGE_ACCESS, GrantRole.ADMIN),
        (Action.MANAGE_SETTINGS, GrantRole.ADMIN),
    ],
)
def test_required_role_pins_every_action(action: Action, role: GrantRole) -> None:
    """Each action requires exactly its documented role."""
    assert required_role(action) is role


def test_required_role_table_covers_every_action() -> None:
    """The required-role table covers all six actions."""
    assert len(list(Action)) == 6


@pytest.mark.parametrize("action", [Action.RUN_INGESTION, Action.VIEW_SOURCES])
def test_reader_grant_ingestor_action_forbidden(action: Action) -> None:
    """A reader grant is forbidden from every action that needs ingestor or admin."""
    grants = [make_grant(ResourceRef(TENANT, PRJ_A, SRC_EMPLOYEES))]

    outcome = action_outcome(grants, action, ResourceRef(TENANT, PRJ_A, SRC_EMPLOYEES))

    assert outcome is ActionOutcome.FORBIDDEN


def hr_grants() -> list[Grant]:
    """Return reader grants on the EMPLOYEES and RECRUITING sources of project A."""
    return [
        make_grant(ResourceRef(TENANT, PRJ_A, SRC_EMPLOYEES), grant_id="gnt_1"),
        make_grant(ResourceRef(TENANT, PRJ_A, SRC_RECRUITING), grant_id="gnt_2"),
    ]


def test_scope_for_hr_user_is_employees_and_recruiting_sources() -> None:
    """Two source grants give a partial scope of exactly those two sources and no projects."""
    scope = scope_for(hr_grants(), TENANT)

    assert scope.coverage is ScopeCoverage.PARTIAL
    assert scope.source_ids == frozenset({SRC_EMPLOYEES, SRC_RECRUITING})
    assert scope.project_ids == frozenset()


def test_scope_for_tenant_grant_is_whole_tenant() -> None:
    """A tenant grant gives the whole-tenant scope."""
    scope = scope_for([make_grant(ResourceRef(TENANT))], TENANT)

    assert scope == AccessScope.whole_tenant(TENANT)


def test_scope_for_no_grants_is_nothing() -> None:
    """With no grants the scope covers nothing."""
    assert scope_for([], TENANT) == AccessScope.nothing(TENANT)


def test_scope_for_ignores_other_tenant_grants() -> None:
    """A grant on another tenant gives this tenant an empty scope."""
    scope = scope_for([make_grant(ResourceRef(OTHER_TENANT))], TENANT)

    assert scope == AccessScope.nothing(TENANT)


def test_scope_for_all_tenants_grant_is_whole_tenant() -> None:
    """An all-tenants grant gives the whole-tenant scope in every tenant."""
    scope = scope_for([make_grant(ResourceRef(OTHER_TENANT, all_tenants=True))], TENANT)

    assert scope == AccessScope.whole_tenant(TENANT)


def test_scope_for_skips_source_inside_covered_project() -> None:
    """A source grant inside an already granted project is left out of the scope."""
    grants = [*hr_grants(), make_grant(ResourceRef(TENANT, PRJ_A), grant_id="gnt_3")]

    scope = scope_for(grants, TENANT)

    assert scope.project_ids == frozenset({PRJ_A})
    assert scope.source_ids == frozenset()


@pytest.mark.parametrize(
    ("scope", "labels", "expected"),
    [
        (AccessScope.whole_tenant(TENANT), SourceLabels(TENANT, "p", "s"), True),
        (AccessScope.whole_tenant(TENANT), SourceLabels(OTHER_TENANT, "p", "s"), False),
        (AccessScope.nothing(TENANT), SourceLabels(TENANT, "p", "s"), False),
        (scope_for(hr_grants(), TENANT), SourceLabels(TENANT, PRJ_A, SRC_EMPLOYEES), True),
        (scope_for(hr_grants(), TENANT), SourceLabels(TENANT, PRJ_A, SRC_OTHER), False),
        (scope_for(hr_grants(), TENANT), SourceLabels(OTHER_TENANT, PRJ_A, SRC_EMPLOYEES), False),
    ],
)
def test_in_scope(scope: AccessScope, labels: SourceLabels, *, expected: bool) -> None:
    """A document is in scope only when its tenant, project or source is covered."""
    assert in_scope(scope, labels) is expected


LOCATED = LocatedResources(
    projects={PRJ_A: TENANT, PRJ_B: TENANT, ProjectId("prj_x"): OTHER_TENANT},
    sources={
        SRC_EMPLOYEES: ResourceRef(TENANT, PRJ_A, SRC_EMPLOYEES),
        SRC_RECRUITING: ResourceRef(TENANT, PRJ_A, SRC_RECRUITING),
        SRC_OTHER: ResourceRef(TENANT, PRJ_A, SRC_OTHER),
        SourceId("src_x"): ResourceRef(OTHER_TENANT, ProjectId("prj_x"), SourceId("src_x")),
    },
)


def test_narrow_empty_returns_scope() -> None:
    """Narrowing with nothing requested returns the scope unchanged."""
    scope = scope_for(hr_grants(), TENANT)

    assert narrow(scope, Narrowing(), LOCATED) is scope


def test_narrow_partially_covered_project_shrinks_to_covered_sources() -> None:
    """Narrowing to a partly covered project shrinks to its covered sources."""
    scope = scope_for(hr_grants(), TENANT)

    result = narrow(scope, Narrowing(project_ids=frozenset({PRJ_A})), LOCATED)

    assert result.coverage is ScopeCoverage.PARTIAL
    assert result.source_ids == frozenset({SRC_EMPLOYEES, SRC_RECRUITING})
    assert result.project_ids == frozenset()


def test_narrow_whole_tenant_to_project_and_source() -> None:
    """Narrowing a whole-tenant scope returns exactly the requested project and source."""
    scope = AccessScope.whole_tenant(TENANT)
    narrowing = Narrowing(project_ids=frozenset({PRJ_B}), source_ids=frozenset({SRC_EMPLOYEES}))

    result = narrow(scope, narrowing, LOCATED)

    assert result.project_ids == frozenset({PRJ_B})
    assert result.source_ids == frozenset({SRC_EMPLOYEES})


def test_narrow_covered_project_gives_that_project() -> None:
    """Narrowing a project-wide scope to a source returns that source."""
    scope = scope_for([make_grant(ResourceRef(TENANT, PRJ_A))], TENANT)

    result = narrow(scope, Narrowing(source_ids=frozenset({SRC_RECRUITING})), LOCATED)

    assert result.source_ids == frozenset({SRC_RECRUITING})


def test_narrow_to_ungranted_source_not_found() -> None:
    """Narrowing to a source outside the scope raises not found."""
    scope = scope_for(hr_grants(), TENANT)

    with pytest.raises(HarborNotFoundError):
        narrow(scope, Narrowing(source_ids=frozenset({SRC_OTHER})), LOCATED)


def test_narrow_nothing_scope_not_found() -> None:
    """Narrowing a scope that covers nothing raises not found."""
    with pytest.raises(HarborNotFoundError):
        narrow(
            AccessScope.nothing(TENANT), Narrowing(source_ids=frozenset({SRC_EMPLOYEES})), LOCATED
        )


def _raised(scope: AccessScope, narrowing: Narrowing) -> HarborNotFoundError:
    with pytest.raises(HarborNotFoundError) as caught:
        narrow(scope, narrowing, LOCATED)
    return caught.value


def _refused_narrowings() -> list[Narrowing]:
    return [
        Narrowing(source_ids=frozenset({SourceId("src_missing")})),
        Narrowing(source_ids=frozenset({SourceId("src_x")})),
        Narrowing(project_ids=frozenset({ProjectId("prj_none")})),
        Narrowing(project_ids=frozenset({ProjectId("prj_x")})),
    ]


@pytest.mark.parametrize(
    ("scope", "extra"),
    [
        (scope_for(hr_grants(), TENANT), [Narrowing(source_ids=frozenset({SRC_OTHER}))]),
        (AccessScope.whole_tenant(TENANT), []),
    ],
)
def test_narrow_unknown_and_ungranted_raise_identical_not_found(
    scope: AccessScope, extra: list[Narrowing]
) -> None:
    """Unknown and ungranted narrowings raise identical not-found errors."""
    errors = [_raised(scope, narrowing) for narrowing in [*_refused_narrowings(), *extra]]

    first = errors[0]
    for error in errors:
        assert type(error) is type(first)
        assert str(error) == str(first) == "not found"
        assert error.args == first.args
        assert vars(error) == vars(first)


@pytest.mark.parametrize("action", list(Action))
def test_action_outcome_rejects_all_tenants_target(action: Action) -> None:
    """Kills the mutant that removes the guard: a reader action on an ALL target would be ALLOWED."""
    grants = [make_grant(ResourceRef(TENANT, all_tenants=True), GrantRole.ADMIN)]

    with pytest.raises(ValueError, match="cannot span all tenants"):
        action_outcome(grants, action, ResourceRef(TENANT, all_tenants=True))
