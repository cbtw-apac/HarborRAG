"""Read-only port for the permission data the access rules need.

Every method raises ``HarborAuthorizationUnavailableError`` when the store cannot be read
and never returns a partial result, so a caller never falls back to wider access. Results
are immutable, and every datetime is timezone-aware UTC.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable

from harborrag_core.schemas.ids import (
    ApiKeyId,
    DocumentId,
    GrantId,
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
    UserId,
)
from harborrag_core.security.access_admin import (
    AccessChange,
    AdminPage,
    AuditActor,
    GroupRecord,
    KeyRecord,
    UserRecord,
)
from harborrag_core.security.access_rules import DocumentFacts, LocatedResources, Narrowing
from harborrag_core.security.grants import Caller, Grant


@dataclass(frozen=True)
class LoadedKey:
    """A stored API key with its owner's groups and their grants.

    Attributes:
        key_id: Public identifier of the key.
        secret_hash: SHA-256 of the whole key; never shown in ``repr``.
        environment: Environment the key was issued for.
        caller: Person or service group the key acts for.
        expires_at: When the key stops being valid, timezone-aware UTC.
        revoked_at: When the key was revoked, timezone-aware UTC, or ``None`` while it is not.
        group_ids: Groups the caller belongs to.
        grants: Grants held by those groups, ordered by grant ID.
        legacy_owner: Old owner, such as ``user-alex``, of a key moved from an earlier
            release; ``None`` for every other key.
    """

    key_id: ApiKeyId
    secret_hash: str = field(repr=False)
    environment: str
    caller: Caller
    expires_at: datetime
    revoked_at: datetime | None
    group_ids: frozenset[GroupId]
    grants: tuple[Grant, ...]
    legacy_owner: str | None = None


@runtime_checkable
class PermissionReader(Protocol):
    """Reads keys, groups, grants, projects, sources and document facts."""

    async def load_key(self, key_id: ApiKeyId) -> LoadedKey | None:
        """Load a key, its owner's groups and their grants in one statement.

        Args:
            key_id: Public identifier taken from the presented key.

        Returns:
            The key, or ``None`` when no key has this ID or its owner no longer exists, such
            as a service key whose group was deleted or a personal key whose user was deleted.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def caller_grants(self, caller: Caller) -> tuple[frozenset[GroupId], tuple[Grant, ...]]:
        """Return the caller's group IDs and the grants those groups hold.

        Read fresh, without any cache, for the admin ``explain`` operation. Only groups
        of ``caller.tenant_id`` count, so a caller named with another tenant has no
        groups and no grants. So does a service caller whose group no longer exists.

        Args:
            caller: Person or service group to look up.

        Returns:
            The group IDs and the grants of those groups, ordered by grant ID.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def locate(self, tenant_id: TenantId, narrowing: Narrowing) -> LocatedResources:
        """Find the projects and sources a request names, in any tenant.

        Also reports whether ``tenant_id`` exists: it has a ``tenants`` row or a project.

        Resolves every named ID that exists, whatever its tenant, and leaves unknown IDs out.
        The rules decide what a foreign tenant's item means, so adapters must not filter by
        ``tenant_id``. The engine also names the caller's own scope source ids, so a
        partly covered project can be mapped to its covered sources.

        Args:
            tenant_id: Tenant of the request; checked for existence only, never used to
                filter the named items.
            narrowing: Projects and sources to find.

        Returns:
            Where each item that exists was found, in read-only mappings.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def document_facts(
        self, document_ids: Collection[DocumentId]
    ) -> Mapping[DocumentId, DocumentFacts]:
        """Return the labels and ACTIVE version of each known document in one statement.

        A document without a full label set, such as a NULL project or source before
        migration 0057, is left out like an unknown one and never raises, so the engine drops
        it as an unknown document. No IDs give an empty mapping without reading the store,
        even when the store is down.

        Args:
            document_ids: Documents to look up; unknown ones are left out.

        Returns:
            The facts of each known, fully labelled document, as a read-only mapping.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...


@runtime_checkable
class AccessAdminStore(Protocol):
    """Writes and reads users, groups, members, grants and keys for the admin functions.

    Used with the owner database role. Every method is scoped to one tenant, and a
    reference to anything outside that tenant counts as missing.
    """

    async def apply(self, change: AccessChange, *, actor: AuditActor, at: datetime) -> bool:
        """Apply one access change and audit it in the same transaction.

        The change and exactly one ``acl_audit_log`` row are written together. The row holds
        ``actor``, the actor's key ID, the action, the target kind and ID, and ``details``
        with IDs and the grant role only: never an email, a display name, a secret hash or a
        revocation reason.

        Changes of one tenant take turns. An actor with a key is checked again in the same
        transaction: its key must still be live and its own, and one of its admin grants
        must still cover the new grant's target, the revoked grant's target, or for any
        other change the whole tenant. Only an admin of all tenants may change or issue a
        key to a group or user that holds an ALL grant. Access that an earlier change took
        away therefore always stops this one. A system actor, which has no key, is not
        checked.

        Args:
            change: What to change.
            actor: Who makes the change.
            at: When the change happens, timezone-aware UTC.

        Returns:
            ``True`` once the change and its audit row are written; ``False`` when it changes
            nothing and writes nothing, which only happens when revoking an already revoked
            key.

        Raises:
            HarborAuthError: The actor's key is gone, revoked, expired or not the actor's;
                or, with ``forbidden`` set, its admin grant no longer covers the change.
            HarborAlreadyExistsError: A duplicate. ``existing_id`` is the existing user ID
                for an email in any case, the group ID for a group name, ``"<group_id>:<user_id>"``
                for a membership, the grant ID for a grant on the same group and target
                whatever its role, and the tenant admin grant ID for a second tenant bootstrap.
            UnknownReferenceError: A group, user, project, source (or a source not in its
                project) or key owner is not in the change's tenant, or a change other than a
                bootstrap names a tenant with no ``tenants`` row. A new grant's project or
                source that is being removed counts as missing. When the store can tell
                which reference failed, ``details["field"]`` names it: ``tenant_id``,
                ``group_id``, ``user_id``, ``project_id``, ``source_id`` or ``owner``. A
                refusal the store cannot attribute carries no field, such as a concurrent
                change that removed a reference after the checks, or a database check on a
                value the admin service never sends. The tenant is checked before anything
                else. A bootstrap creates the ``tenants`` row if it is missing.
            HarborNotFoundError: A grant, membership, group or key is missing from the tenant,
                or its group or owner holds an ALL grant out of the actor's reach. It is
                checked before the last-admin refusal below.
            HarborInUseError: A group still has grants, members or any key row; ``details``
                holds ``grant_ids``, ``member_user_ids`` and ``key_ids``. Or a member removal
                or a grant revocation would take the tenant's last tenant admins away. A
                tenant admin is a user in a group holding an ADMIN grant on the whole
                tenant, with no project and no source. The change is refused only when the
                tenant has a tenant admin before it and none after it. A tenant that already
                has none is not refused, so an orphaned admin grant can still be revoked.
                The message is ``the change would leave the tenant without an admin``.
                ``details`` holds ``admin_group_ids`` and ``admin_user_ids``, the tenant
                admins before the change. The check runs in the change's transaction, and
                changes that can cut an admin take turns per tenant, so concurrent removals
                never leave the tenant without one. Key revocation is never refused, so a
                leaked key always stays revocable.
            AccessChangeNotAppliedError: The store failed before the commit; nothing changed.
            HarborAuthorizationUnavailableError: The store failed during the commit, so it is
                unknown whether the change was made.
        """
        ...

    async def find_grant(self, tenant_id: TenantId, grant_id: GrantId) -> Grant | None:
        """Find a grant of the tenant.

        Args:
            tenant_id: Tenant that owns the grant.
            grant_id: Grant to find.

        Returns:
            The grant, or ``None`` when the tenant has none with this ID.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def find_key(self, tenant_id: TenantId, key_id: ApiKeyId) -> KeyRecord | None:
        """Find a key of the tenant.

        Args:
            tenant_id: Tenant of the key's owner.
            key_id: Key to find.

        Returns:
            The key, or ``None`` when the tenant has none with this ID.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def has_user(self, tenant_id: TenantId, user_id: UserId) -> bool:
        """Tell whether the tenant has a user.

        Args:
            tenant_id: Tenant to look in.
            user_id: User to look for.

        Returns:
            ``True`` when the user exists in the tenant.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def find_user_by_email(self, tenant_id: TenantId, email: str) -> UserRecord | None:
        """Find the tenant's user with an email, whatever case it was stored in.

        Read-only: writes no audit row. A user of another tenant with the same email is
        never returned.

        Args:
            tenant_id: Tenant to look in.
            email: Normalized email, as ``normalize_email`` returns it.

        Returns:
            The user, or ``None`` when the tenant has none with this email.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def list_users(
        self, tenant_id: TenantId, *, limit: int, after: str | None
    ) -> AdminPage[UserRecord]:
        """List the tenant's users by ID ascending.

        Args:
            tenant_id: Tenant to list.
            limit: Page size, already validated by the caller.
            after: Last user ID of the previous page, exclusive; ``None`` for the first page.

        Returns:
            One page, with ``next_cursor`` set when more users follow.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def list_groups(
        self, tenant_id: TenantId, *, limit: int, after: str | None
    ) -> AdminPage[GroupRecord]:
        """List the tenant's groups by ID ascending.

        Args:
            tenant_id: Tenant to list.
            limit: Page size, already validated by the caller.
            after: Last group ID of the previous page, exclusive; ``None`` for the first page.

        Returns:
            One page, with ``next_cursor`` set when more groups follow.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def list_members(
        self, tenant_id: TenantId, group_id: GroupId, *, limit: int, after: str | None
    ) -> AdminPage[UserRecord]:
        """List the users of a group by user ID ascending.

        Args:
            tenant_id: Tenant of the group.
            group_id: Group whose members to list.
            limit: Page size, already validated by the caller.
            after: Last user ID of the previous page, exclusive; ``None`` for the first page.

        Returns:
            One page, with ``next_cursor`` set when more members follow.

        Raises:
            HarborNotFoundError: The group is not in the tenant.
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def list_grants(
        self, tenant_id: TenantId, *, group_id: GroupId | None, limit: int, after: str | None
    ) -> AdminPage[Grant]:
        """List the tenant's grants by grant ID ascending.

        Args:
            tenant_id: Tenant to list.
            group_id: Only the grants of this group, or ``None`` for all.
            limit: Page size, already validated by the caller.
            after: Last grant ID of the previous page, exclusive; ``None`` for the first page.

        Returns:
            One page, with ``next_cursor`` set when more grants follow.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def list_keys(
        self, tenant_id: TenantId, *, limit: int, after: str | None
    ) -> AdminPage[KeyRecord]:
        """List the tenant's keys by key ID ascending.

        Args:
            tenant_id: Tenant of the keys' owners.
            limit: Page size, already validated by the caller.
            after: Last key ID of the previous page, exclusive; ``None`` for the first page.

        Returns:
            One page, with ``next_cursor`` set when more keys follow.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...

    async def grants_naming(
        self, tenant_id: TenantId, *, project_id: ProjectId, source_id: SourceId | None = None
    ) -> tuple[GrantId, ...]:
        """List the grants that point at a source, or at a project and any of its sources.

        Grants name projects and sources through RESTRICT keys, so a delete of either is
        refused while one exists. Read-only: writes no audit row. A tenant or ALL grant
        names no project or source, so it never counts.

        Args:
            tenant_id: Tenant of the grants.
            project_id: Project to look for.
            source_id: Only the grants on this source; ``None`` for the grants on the
                project and on any of its sources.

        Returns:
            The grant IDs in ascending order, empty when none exists.

        Raises:
            HarborAuthorizationUnavailableError: The store could not be read.
        """
        ...
