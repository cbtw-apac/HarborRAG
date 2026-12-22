"""Grants, callers and the resources they name.

These are in-memory values. Grants name groups only, are additive and carry no deny rules.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType

from harborrag_core.schemas.ids import (
    ApiKeyId,
    GrantId,
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
    UserId,
)


class GrantRole(StrEnum):
    """What a grant allows on its target, from least to most."""

    READER = "reader"
    INGESTOR = "ingestor"
    ADMIN = "admin"


ROLE_RANK: Mapping[GrantRole, int] = MappingProxyType(
    {GrantRole.READER: 1, GrantRole.INGESTOR: 2, GrantRole.ADMIN: 3}
)


class CallerKind(StrEnum):
    """Whether a caller acts as a person or as a service group."""

    USER = "user"
    SERVICE = "service"


@dataclass(frozen=True)
class ResourceRef:
    """A tenant, one project of it, or one source of that project.

    ``tenant_id`` is always concrete. For an ALL grant it is the group's own tenant and
    ``all_tenants`` is set.

    Attributes:
        tenant_id: Tenant the reference sits in.
        project_id: Project inside the tenant, or ``None`` for the whole tenant.
        source_id: Source inside the project, or ``None`` for the whole project.
        all_tenants: The reference spans every tenant; allowed only without project or source.
    """

    tenant_id: TenantId
    project_id: ProjectId | None = None
    source_id: SourceId | None = None
    all_tenants: bool = False

    def __post_init__(self) -> None:
        """Reject a source without a project, and ALL mode with a project or source."""
        if self.source_id is not None and self.project_id is None:
            raise ValueError("a source reference needs a project")
        if self.all_tenants and (self.project_id is not None or self.source_id is not None):
            raise ValueError("an all-tenants reference cannot name a project or source")


@dataclass(frozen=True)
class Grant:
    """One role a group holds on one target.

    Attributes:
        grant_id: Identifier of the grant.
        group_id: Group that holds the role.
        target: Tenant, project or source the role applies to.
        role: Role the group holds.
    """

    grant_id: GrantId
    group_id: GroupId
    target: ResourceRef
    role: GrantRole


@dataclass(frozen=True)
class Caller:
    """The person or service group behind a request.

    Attributes:
        kind: Whether ``id`` is a user or a service group.
        id: User ID for a user, group ID for a service.
        tenant_id: Tenant the caller belongs to.
    """

    kind: CallerKind
    id: UserId | GroupId
    tenant_id: TenantId

    @property
    def principal_id(self) -> str:
        """The caller as ``user:<id>`` or ``group:<id>``."""
        prefix = "user" if self.kind is CallerKind.USER else "group"
        return f"{prefix}:{self.id}"


@dataclass(frozen=True)
class CallerAccess:
    """Everything the rules need to know about a caller whose key was verified.

    Attributes:
        caller: Who the key acts for.
        key_id: Key that authenticated the request.
        group_ids: Groups the caller belongs to.
        grants: Grants held by those groups.
        key_expires_at: When the key stops being valid.
        legacy_owner: Old owner, such as ``user-alex``, that a key moved from an earlier
            release still acts for, so it owns that owner's conversations. Never part of
            what the caller may read; ``None`` for every other key.
    """

    caller: Caller
    key_id: ApiKeyId
    group_ids: frozenset[GroupId]
    grants: tuple[Grant, ...]
    key_expires_at: datetime
    legacy_owner: str | None = None


def covers(target: ResourceRef, resource: ResourceRef) -> bool:
    """Tell whether ``target`` is at or above ``resource`` in the tenant, project, source tree."""
    if target.all_tenants:
        return True
    if resource.all_tenants or target.tenant_id != resource.tenant_id:
        return False
    if target.project_id is None:
        return True
    if target.project_id != resource.project_id:
        return False
    return target.source_id is None or target.source_id == resource.source_id


def reaches(target: ResourceRef, resource: ResourceRef) -> bool:
    """Tell whether ``target`` covers ``resource`` or ``resource`` covers ``target``."""
    return covers(target, resource) or covers(resource, target)
