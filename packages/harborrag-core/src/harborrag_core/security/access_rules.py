"""The read rule, the action rule, scope building and narrowing over in-memory grants.

These functions never perform I/O: callers load grants and document facts and pass them in.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import assert_never

from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import (
    DocumentId,
    DocumentVersionId,
    GrantId,
    ProjectId,
    SourceId,
    TenantId,
)
from harborrag_core.security.context import AccessScope, ScopeCoverage
from harborrag_core.security.grants import ROLE_RANK, Grant, GrantRole, ResourceRef, covers, reaches

NOT_FOUND_MESSAGE = "not found"
INVALID_KEY_MESSAGE = "invalid API key"
FORBIDDEN_MESSAGE = "forbidden"
ABSENT_DOCUMENT_ID = DocumentId(f"document:{'z' * 64}")
"""A document ID that no document can have, checked when a read by ID finds no document.

Real document IDs end in a lowercase SHA-256 hex digest, which never holds ``z``. Checking
this ID gives a read of a missing item the same single permission-store lookup as a read
of an item outside the caller's grants. Neither the latency nor a store outage then tells
the caller whether the hidden item exists.
"""


class Action(StrEnum):
    """Something a caller asks to do, each needing one role."""

    SEARCH = "search"
    READ_DOCUMENT = "read_document"
    RUN_INGESTION = "run_ingestion"
    VIEW_SOURCES = "view_sources"
    MANAGE_ACCESS = "manage_access"
    MANAGE_SETTINGS = "manage_settings"


def required_role(action: Action) -> GrantRole:
    """Return the lowest role that may perform ``action``."""
    match action:
        case Action.SEARCH | Action.READ_DOCUMENT:
            return GrantRole.READER
        case Action.RUN_INGESTION | Action.VIEW_SOURCES:
            return GrantRole.INGESTOR
        case Action.MANAGE_ACCESS | Action.MANAGE_SETTINGS:
            return GrantRole.ADMIN
        case _:
            assert_never(action)


class ActionOutcome(StrEnum):
    """How a request for an action ends."""

    ALLOWED = "allowed"
    NOT_FOUND = "not_found"
    FORBIDDEN = "forbidden"


def action_outcome(grants: Sequence[Grant], action: Action, target: ResourceRef) -> ActionOutcome:
    """Decide whether the grants let a caller perform ``action`` on ``target``.

    A target no grant reaches is ``NOT_FOUND``, the same as a missing one. A reader action
    is allowed once a grant reaches the target, even one below it: a source grant makes its
    project and tenant visible. That ``ALLOWED`` never means the whole target may be read, so
    a reader action must still limit its data with ``scope_for`` and ``narrow``. Any other
    action needs a grant that covers the target with a high enough role.

    Args:
        grants: Grants of the caller's groups.
        action: What the caller asks to do.
        target: Tenant, project or source the action applies to.

    Returns:
        ``ALLOWED``, ``NOT_FOUND`` when no grant reaches the target, or ``FORBIDDEN`` when
        the roles are too low.

    Raises:
        ValueError: ``target`` spans all tenants; only grants do, never an action.
    """
    if target.all_tenants:
        raise ValueError("an action target cannot span all tenants")
    if not any(reaches(grant.target, target) for grant in grants):
        return ActionOutcome.NOT_FOUND
    needed = required_role(action)
    if needed is GrantRole.READER:
        return ActionOutcome.ALLOWED
    if any(
        covers(grant.target, target) and ROLE_RANK[grant.role] >= ROLE_RANK[needed]
        for grant in grants
    ):
        return ActionOutcome.ALLOWED
    return ActionOutcome.FORBIDDEN


@dataclass(frozen=True)
class DocumentFacts:
    """What the store knows about one document.

    Attributes:
        document_id: Document the facts describe.
        labels: Tenant, project and source the document belongs to.
        active_version_id: The one ACTIVE version, or ``None`` when no version is active.
    """

    document_id: DocumentId
    labels: SourceLabels
    active_version_id: DocumentVersionId | None


@dataclass(frozen=True)
class CandidateRef:
    """A retrieval candidate to check before it is returned.

    Attributes:
        document_id: Document the candidate came from.
        document_version_id: Version of the document the candidate came from.
    """

    document_id: DocumentId
    document_version_id: DocumentVersionId


class DenyReason(StrEnum):
    """Why a read was refused."""

    NO_COVERING_GRANT = "no_covering_grant"
    NOT_ACTIVE = "not_active"
    UNKNOWN_DOCUMENT = "unknown_document"
    KEY_NOT_LIVE = "key_not_live"


@dataclass(frozen=True)
class ReadDecision:
    """The answer to whether one document version may be read.

    Attributes:
        allowed: The version may be read.
        grant_id: The most specific grant that allows it, or ``None`` when refused.
        reason: Why it was refused, or ``None`` when allowed.
    """

    allowed: bool
    grant_id: GrantId | None
    reason: DenyReason | None


def _specificity(grant: Grant) -> tuple[int, str]:
    target = grant.target
    if target.all_tenants:
        level = 3
    elif target.project_id is None:
        level = 2
    elif target.source_id is None:
        level = 1
    else:
        level = 0
    return level, grant.grant_id


def read_decision(
    grants: Sequence[Grant], facts: DocumentFacts | None, version_id: DocumentVersionId
) -> ReadDecision:
    """Decide whether ``version_id`` of a document may be read.

    Checks that the document is known, that a grant of any role covers it, and only then
    that the version is its ACTIVE one, so a caller with no covering grant learns nothing
    about the document's versions. The deciding grant is the most specific: source,
    project, tenant, then ALL, then the lowest grant ID.
    """
    if facts is None:
        return ReadDecision(allowed=False, grant_id=None, reason=DenyReason.UNKNOWN_DOCUMENT)
    resource = ResourceRef(
        TenantId(facts.labels.tenant_id),
        ProjectId(facts.labels.project_id),
        SourceId(facts.labels.source_id),
    )
    covering = [grant for grant in grants if covers(grant.target, resource)]
    if not covering:
        return ReadDecision(allowed=False, grant_id=None, reason=DenyReason.NO_COVERING_GRANT)
    if facts.active_version_id != version_id:
        return ReadDecision(allowed=False, grant_id=None, reason=DenyReason.NOT_ACTIVE)
    return ReadDecision(
        allowed=True, grant_id=min(covering, key=_specificity).grant_id, reason=None
    )


def scope_for(grants: Sequence[Grant], tenant_id: TenantId) -> AccessScope:
    """Build the part of ``tenant_id`` the grants let a caller read.

    Grants in other tenants are ignored. A source grant inside a fully covered project adds
    nothing.
    """
    if any(
        grant.target.all_tenants
        or (grant.target.tenant_id == tenant_id and grant.target.project_id is None)
        for grant in grants
    ):
        return AccessScope.whole_tenant(tenant_id)
    in_tenant = [grant.target for grant in grants if grant.target.tenant_id == tenant_id]
    project_ids = frozenset(
        target.project_id
        for target in in_tenant
        if target.project_id is not None and target.source_id is None
    )
    source_ids = frozenset(
        target.source_id
        for target in in_tenant
        if target.source_id is not None and target.project_id not in project_ids
    )
    if not project_ids and not source_ids:
        return AccessScope.nothing(tenant_id)
    return AccessScope(
        tenant_id=tenant_id,
        coverage=ScopeCoverage.PARTIAL,
        project_ids=project_ids,
        source_ids=source_ids,
    )


def in_scope(scope: AccessScope, labels: SourceLabels) -> bool:
    """Tell whether a document with ``labels`` lies inside ``scope``."""
    if labels.tenant_id != scope.tenant_id:
        return False
    match scope.coverage:
        case ScopeCoverage.NOTHING:
            return False
        case ScopeCoverage.TENANT:
            return True
        case ScopeCoverage.PARTIAL:
            return (
                ProjectId(labels.project_id) in scope.project_ids
                or SourceId(labels.source_id) in scope.source_ids
            )
        case _:
            assert_never(scope.coverage)


@dataclass(frozen=True)
class Narrowing:
    """Projects and sources a request names to shrink its scope.

    Attributes:
        project_ids: Projects the request is limited to.
        source_ids: Sources the request is limited to.
    """

    project_ids: frozenset[ProjectId] = frozenset()
    source_ids: frozenset[SourceId] = frozenset()


@dataclass(frozen=True)
class LocatedResources:
    """Where the store found each project and source a request named.

    Besides the named items it holds the sources of the scope being narrowed, so a project
    the scope covers only in part can be mapped to its covered sources. Both mappings are
    read-only.

    Attributes:
        projects: Tenant of each project that exists.
        sources: Tenant, project and source of each source that exists.
        tenant_exists: The requested tenant has a ``tenants`` row or a project; ``False`` when
            unknown, so a caller never reaches a tenant the store did not confirm.
    """

    projects: Mapping[ProjectId, TenantId]
    sources: Mapping[SourceId, ResourceRef]
    tenant_exists: bool = False


def narrow(scope: AccessScope, narrowing: Narrowing, located: LocatedResources) -> AccessScope:
    """Shrink ``scope`` to the projects and sources a request names.

    A project the scope covers only in part gives its covered sources.

    Args:
        scope: Scope the caller is allowed.
        narrowing: Projects and sources the request names; empty keeps ``scope``.
        located: Where the store found each named item.

    Returns:
        ``scope`` for an empty narrowing, else a partial scope of what the named items give.

    Raises:
        HarborNotFoundError: A named item is unknown, in another tenant or outside the scope.
            The error is the same for every cause.
    """
    if not narrowing.project_ids and not narrowing.source_ids:
        return scope
    project_ids: set[ProjectId] = set()
    source_ids: set[SourceId] = set()
    for source_id in narrowing.source_ids:
        source_ids.add(_named_source(scope, source_id, located))
    for project_id in narrowing.project_ids:
        whole, sources = _named_project(scope, project_id, located)
        if whole:
            project_ids.add(project_id)
        source_ids |= sources
    return AccessScope(
        tenant_id=scope.tenant_id,
        coverage=ScopeCoverage.PARTIAL,
        project_ids=frozenset(project_ids),
        source_ids=frozenset(source_ids),
    )


def _not_found() -> HarborNotFoundError:
    return HarborNotFoundError(NOT_FOUND_MESSAGE)


def _named_source(scope: AccessScope, source_id: SourceId, located: LocatedResources) -> SourceId:
    ref = located.sources.get(source_id)
    if ref is None or ref.tenant_id != scope.tenant_id:
        raise _not_found()
    labels_in_scope = (
        scope.coverage is ScopeCoverage.TENANT
        or source_id in scope.source_ids
        or ref.project_id in scope.project_ids
    )
    if not labels_in_scope:
        raise _not_found()
    return source_id


def _named_project(
    scope: AccessScope, project_id: ProjectId, located: LocatedResources
) -> tuple[bool, frozenset[SourceId]]:
    """Return whether the whole project is in scope, else its covered sources."""
    if located.projects.get(project_id) != scope.tenant_id:
        raise _not_found()
    if scope.coverage is ScopeCoverage.TENANT or project_id in scope.project_ids:
        return True, frozenset()
    covered = frozenset(_covered_sources_of(project_id, scope, located.sources.items()))
    if not covered:
        raise _not_found()
    return False, covered


def _covered_sources_of(
    project_id: ProjectId,
    scope: AccessScope,
    sources: Iterable[tuple[SourceId, ResourceRef]],
) -> Iterable[SourceId]:
    return (
        source_id
        for source_id, ref in sources
        if ref.project_id == project_id and source_id in scope.source_ids
    )
