"""Admin use cases for the users, groups, members, grants and keys of one tenant.

Every method re-reads the actor's grants from the permission store and authorizes against
them before it reaches the admin store; the grants cached in ``CallerAccess`` are never
trusted. A change never leaves the actor's tenant. Nothing here logs, and the only secret
returned is a new raw key, shown once.

Typical usage example:

    admin = AccessAdminService(reader, store, options, forget_key=access.forget_key)
    user_id = await admin.add_user(actor, email="hr.user@example.com", display_name="HR")
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Sequence
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import assert_never

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborAuthorizationUnavailableError,
    HarborNotFoundError,
    UnknownReferenceError,
)
from harborrag_core.ports.access import AccessAdminStore, PermissionReader
from harborrag_core.schemas.ids import (
    GRANT_ID_PREFIX,
    GROUP_ID_PREFIX,
    USER_ID_PREFIX,
    ApiKeyId,
    DocumentId,
    GrantId,
    GroupId,
    TenantId,
    UserId,
    new_grant_id,
)
from harborrag_core.security.access_admin import (
    MAX_ADMIN_PAGE_LIMIT,
    AccessChange,
    AccessExplanation,
    AdminPage,
    AuditActor,
    GrantRevocation,
    GroupDeletion,
    GroupRecord,
    IssuedKey,
    KeyIssue,
    KeyRecord,
    KeyRevocation,
    KeyRotation,
    MembershipRemoval,
    NewGrant,
    NewMembership,
    TenantBootstrap,
    UserRecord,
)
from harborrag_core.security.access_rules import (
    FORBIDDEN_MESSAGE,
    NOT_FOUND_MESSAGE,
    Action,
    ActionOutcome,
    action_outcome,
)
from harborrag_core.security.api_keys import KEY_ENVIRONMENTS, KEY_ID_LENGTH, generate_key
from harborrag_core.security.grants import (
    Caller,
    CallerAccess,
    CallerKind,
    Grant,
    GrantRole,
    ResourceRef,
    covers,
)

from .access_admin_explain import explanation, key_explanation
from .access_admin_inputs import (
    MAX_REASON_LENGTH,
    bounded,
    check_bootstrap,
    check_grace,
    check_grant_target,
    check_key_name,
    check_lifetime,
    check_reissue,
    checked_email,
    new_group,
    new_user,
    page_after,
)

DEFAULT_ADMIN_GROUP = "tenant-admins"
_STUCK_PAGE_MESSAGE = "permission store returned a grant page that does not advance"

_ID_HEX_LENGTH = 32
_USER_CURSOR_RE = re.compile(rf"{USER_ID_PREFIX}[0-9a-f]{{{_ID_HEX_LENGTH}}}")
_GROUP_CURSOR_RE = re.compile(rf"{GROUP_ID_PREFIX}[0-9a-f]{{{_ID_HEX_LENGTH}}}")
_GRANT_CURSOR_RE = re.compile(rf"{GRANT_ID_PREFIX}[0-9a-f]{{{_ID_HEX_LENGTH}}}")
_KEY_CURSOR_RE = re.compile(rf"[0-9a-f]{{{KEY_ID_LENGTH}}}")
_NO_PATH_FIELDS: frozenset[str] = frozenset()
_GROUP_PATH_FIELDS = frozenset({"group_id"})
_MEMBERSHIP_PATH_FIELDS = frozenset({"group_id", "user_id"})
_ROTATED_KEY_PATH_FIELDS = frozenset({"owner"})


@dataclass(frozen=True)
class AccessAdminOptions:
    """Settings of the admin service.

    Attributes:
        environment: Environment of the keys issued: ``dev``, ``staging`` or ``prod``. It
            also sets the longest key lifetime.
    """

    environment: str

    def __post_init__(self) -> None:
        """Reject an unknown environment."""
        if self.environment not in KEY_ENVIRONMENTS:
            raise ValueError(f"environment must be one of {', '.join(KEY_ENVIRONMENTS)}")


@dataclass(frozen=True)
class BootstrapRequest:
    """What a tenant's first admin is made of, or which admin gets a recovery key.

    Attributes:
        tenant_id: Tenant to bootstrap: 1 to 128 ASCII letters, digits, ``.``, ``_`` or
            ``-``, starting with a letter or digit.
        email: Admin's email in any case; stored lowercase.
        display_name: Admin's name in listings, 1 to 256 characters once stripped. Not
            used by ``reissue_admin_key``.
        operator: Who runs the bootstrap, 1 to 143 characters once stripped; recorded in
            the audit row.
        key_name: Name of the admin's key, matching ``KEY_NAME_RE``.
        lifetime: Key lifetime, from 1 hour to the environment's maximum.
        group_name: Admin group name, 1 to 128 characters once stripped. Not used by
            ``reissue_admin_key``.
    """

    tenant_id: TenantId
    email: str
    display_name: str
    operator: str
    key_name: str
    lifetime: timedelta
    group_name: str = DEFAULT_ADMIN_GROUP


@dataclass(frozen=True)
class BootstrapResult:
    """The first admin of a tenant.

    Attributes:
        user_id: The admin user.
        group_id: The admin group the user joined.
        grant_id: The group's admin grant on the whole tenant.
        key: The user's key, with the raw key shown this once.
    """

    user_id: UserId
    group_id: GroupId
    grant_id: GrantId
    key: IssuedKey


class AccessAdminService:
    """Applies access changes for an admin after checking the admin's fresh grants.

    User, group, member and key changes, ``explain`` and the listings need an admin grant
    on the actor's whole tenant. ``grant`` and ``revoke_grant`` need one covering the
    grant's target, and ``list_grants`` shows only grants the actor's admin grants cover.
    A principal holding an ALL grant is managed only by an admin with an ALL admin grant:
    a group holding one, with its members, grants and keys, and every user in such a group,
    with that user's keys and ``explain``. Anyone else gets ``HarborNotFoundError`` for it:
    the same 404 as an unknown ID taken from the path, while an unknown reference in the
    body (``issue_key``'s owner, ``grant``'s group) gives ``UnknownReferenceError``.
    ``list_grants`` hides its grants, but ``list_groups`` and ``list_keys`` still list the
    group and its keys.

    Every method that takes an actor raises ``HarborNotFoundError`` when the actor's grants
    never reach what it manages, the same as a missing item, and ``HarborAuthError`` with
    ``forbidden`` set when they reach it without an admin grant covering it. Every method
    raises ``HarborAuthorizationUnavailableError`` when a store cannot be read or written.
    An ID taken from the request path that is unknown or in another tenant gives the same
    ``HarborNotFoundError``. A malformed argument gives ``HarborValidationError`` with
    ``details["field"]`` naming it.

    Args:
        reader: Permission store to read the actor's grants and document facts from.
        store: Admin store that applies and audits each change.
        options: Environment of the keys this service issues.
        forget_key: Drops a key's cached access contexts in this process, such as
            ``AccessService.forget_key``; called after a key is revoked or rotated.
        clock: Wall clock for change times and key expiry, replaceable in tests.
    """

    def __init__(
        self,
        reader: PermissionReader,
        store: AccessAdminStore,
        options: AccessAdminOptions,
        *,
        forget_key: Callable[[ApiKeyId], None],
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._reader = reader
        self._store = store
        self._options = options
        self._forget_key = forget_key
        self._clock = clock

    async def bootstrap_admin(
        self, request: BootstrapRequest, *, deliver: Callable[[IssuedKey], Awaitable[None]]
    ) -> BootstrapResult:
        """Create a tenant's first admin: a user, an admin group, its tenant grant and a key.

        Runs without an actor, for an operator with direct store access. The audit row
        names ``system:bootstrap:<operator>``. The store creates the tenant if it is missing.

        The key is handed to ``deliver`` before anything is committed, so a delivery that
        fails writes nothing. The secret therefore exists outside the process before the
        key is live: a crash between delivery and commit leaves a file whose key never
        became valid. A commit that fails after delivery is not undone here, and the caller
        owns what ``deliver`` wrote. Only ``HarborAlreadyExistsError``,
        ``HarborValidationError`` and ``AccessChangeNotAppliedError`` say nothing was
        committed; after any other failure it is unknown whether the key is live.

        Args:
            request: Tenant, admin user, operator, key and admin group to create.
            deliver: Gets the new key, with its raw secret, and puts the secret where its
                holder can read it. An exception it raises propagates unchanged.

        Returns:
            The new IDs and the key, with the raw key shown this once.

        Raises:
            HarborValidationError: A field of the request is out of bounds, such as a tenant
                ID that ``check_tenant_id`` refuses; ``details["field"]`` names it.
            HarborAlreadyExistsError: The tenant already has a tenant-wide admin grant, or the
                email or group name is taken.
        """
        tenant_id = request.tenant_id
        check_bootstrap(request, self._options.environment)
        user = new_user(tenant_id, request.email, request.display_name)
        group = new_group(tenant_id, request.group_name, field="group_name")
        grant = Grant(new_grant_id(), group.group_id, ResourceRef(tenant_id), GrantRole.ADMIN)
        now = self._clock()
        issue, issued = self._new_key(
            Caller(CallerKind.USER, user.user_id, tenant_id),
            request.key_name,
            now + request.lifetime,
        )
        await deliver(issued)
        await self._store.apply(
            TenantBootstrap(user, group, NewGrant(grant), issue),
            actor=AuditActor.system(f"bootstrap:{request.operator.strip()}"),
            at=now,
        )
        return BootstrapResult(user.user_id, group.group_id, grant.grant_id, issued)

    async def reissue_admin_key(
        self, request: BootstrapRequest, *, deliver: Callable[[IssuedKey], Awaitable[None]]
    ) -> IssuedKey:
        """Issue a new key to an existing admin of the whole tenant, as a bootstrap does.

        For an admin whose key expired, was revoked or was lost, or is about to expire. The
        admin's other keys stay as they are, so a lost key must be revoked too. Runs without
        an actor, for an operator with direct store access, and adds no user, group or
        grant: the user named by ``request.email`` must be in a group holding an admin
        grant on the whole tenant. The audit row is ``key.issued`` by
        ``system:bootstrap:<operator>``. The key is delivered before it is committed, with
        the same outcomes as ``bootstrap_admin``.

        Args:
            request: Tenant, admin email, operator, key name and lifetime. The display name
                and group name are not used.
            deliver: Gets the new key, with its raw secret, and puts the secret where its
                holder can read it. An exception it raises propagates unchanged.

        Returns:
            The key, with the raw key shown this once.

        Raises:
            HarborValidationError: A field of the request is out of bounds, such as a tenant
                ID that ``check_tenant_id`` refuses; ``details["field"]`` names it.
            HarborNotFoundError: No user of the tenant has this email and an admin grant on
                the whole tenant; the same error whichever part is missing.
        """
        tenant_id = request.tenant_id
        check_reissue(request, self._options.environment)
        admin = await self._tenant_admin_by_email(tenant_id, checked_email(request.email))
        now = self._clock()
        issue, issued = self._new_key(admin, request.key_name, now + request.lifetime)
        await deliver(issued)
        actor = AuditActor.system(f"bootstrap:{request.operator.strip()}")
        await self._store.apply(issue, actor=actor, at=now)
        return issued

    async def add_user(self, actor: CallerAccess, *, email: str, display_name: str) -> UserId:
        """Add a person to the actor's tenant.

        Args:
            actor: The admin, as ``AccessService.context_for_key`` gave it.
            email: Email in any case; stored lowercase.
            display_name: Name shown in listings, 1 to 256 characters once stripped.

        Returns:
            The new user's ID.

        Raises:
            HarborAlreadyExistsError: The email exists in any case; ``existing_id`` names
                that user.
        """
        await self._require_tenant_admin(actor)
        user = new_user(actor.caller.tenant_id, email, display_name)
        await self._apply(user, actor)
        return user.user_id

    async def create_group(self, actor: CallerAccess, *, name: str) -> GroupId:
        """Create a group in the actor's tenant.

        Args:
            actor: The admin.
            name: Group name, 1 to 128 characters once stripped.

        Returns:
            The new group's ID.

        Raises:
            HarborAlreadyExistsError: The tenant has a group of that name; ``existing_id``
                names it.
        """
        await self._require_tenant_admin(actor)
        group = new_group(actor.caller.tenant_id, name, field="name")
        await self._apply(group, actor)
        return group.group_id

    async def add_member(self, actor: CallerAccess, *, group_id: GroupId, user_id: UserId) -> str:
        """Add a user of the actor's tenant to one of its groups.

        Args:
            actor: The admin.
            group_id: Group to join, taken from the path.
            user_id: User who joins, taken from the request body.

        Returns:
            The membership's ID, ``<group_id>:<user_id>``.

        Raises:
            HarborNotFoundError: The group is unknown, in another tenant, or holds an ALL
                grant the actor cannot reach.
            UnknownReferenceError: The user is unknown or in another tenant.
            HarborAlreadyExistsError: The user is already a member; ``existing_id`` is
                ``<group_id>:<user_id>``.
        """
        grants = await self._require_tenant_admin(actor)
        await self._require_group_reach(grants, actor.caller.tenant_id, group_id)
        membership = NewMembership(actor.caller.tenant_id, group_id, user_id)
        await self._apply(membership, actor, path_fields=_GROUP_PATH_FIELDS)
        return membership.membership_id

    async def remove_member(
        self, actor: CallerAccess, *, group_id: GroupId, user_id: UserId
    ) -> None:
        """Remove a user from a group of the actor's tenant.

        Args:
            actor: The admin.
            group_id: Group to leave, taken from the path.
            user_id: User who leaves, taken from the path.

        Raises:
            HarborNotFoundError: The group, the user or the membership is missing from the
                tenant, or the group holds an ALL grant the actor cannot reach.
        """
        grants = await self._require_tenant_admin(actor)
        await self._require_group_reach(grants, actor.caller.tenant_id, group_id)
        removal = MembershipRemoval(actor.caller.tenant_id, group_id, user_id)
        await self._apply(removal, actor, path_fields=_MEMBERSHIP_PATH_FIELDS)

    async def delete_group(self, actor: CallerAccess, *, group_id: GroupId) -> None:
        """Delete a group of the actor's tenant that nothing depends on.

        Args:
            actor: The admin.
            group_id: Group to delete, taken from the path.

        Raises:
            HarborNotFoundError: The group is unknown, in another tenant, or holds an ALL
                grant the actor cannot reach.
            HarborInUseError: The group still has grants, members or keys; ``details``
                lists them.
        """
        grants = await self._require_tenant_admin(actor)
        await self._require_group_reach(grants, actor.caller.tenant_id, group_id)
        deletion = GroupDeletion(actor.caller.tenant_id, group_id)
        await self._apply(deletion, actor, path_fields=_GROUP_PATH_FIELDS)

    async def grant(
        self, actor: CallerAccess, *, group_id: GroupId, target: ResourceRef, role: GrantRole
    ) -> GrantId:
        """Give a group of the actor's tenant a role on a tenant, project or source.

        The actor needs an admin grant covering ``target``. A group holds at most one grant
        per target; changing a role means revoking the grant and granting again.

        Args:
            actor: The admin.
            group_id: Group that gets the role, taken from the request body.
            target: The actor's tenant, one of its projects, or one source of that project.
            role: Role to give.

        Returns:
            The new grant's ID.

        Raises:
            HarborValidationError: ``target`` spans all tenants or names another tenant,
                each with its own message.
            UnknownReferenceError: The group, project or source is not in the tenant, or the
                source is not in the project; ``details["field"]`` names which.
            HarborAlreadyExistsError: The group already holds a grant on ``target``;
                ``existing_id`` names it.
            HarborNotFoundError: The group holds an ALL grant the actor cannot reach.
        """
        check_grant_target(target, actor.caller.tenant_id)
        grants = await self._fresh_grants(actor)
        _raise_unless_allowed(_manage_outcome(grants, target))
        await self._require_group_reach(grants, actor.caller.tenant_id, group_id)
        grant = Grant(new_grant_id(), group_id, target, role)
        await self._apply(NewGrant(grant), actor)
        return grant.grant_id

    async def revoke_grant(self, actor: CallerAccess, *, grant_id: GrantId) -> None:
        """Revoke a grant of the actor's tenant that the actor's admin grants cover.

        Args:
            actor: The admin.
            grant_id: Grant to revoke, taken from the path.

        Raises:
            HarborNotFoundError: The grant is unknown, in another tenant, outside the
                actor's reach, or held by a group holding an ALL grant the actor cannot reach.
        """
        grants = await self._fresh_grants(actor)
        found = await self._store.find_grant(actor.caller.tenant_id, grant_id)
        if found is None:
            raise _not_found()
        _raise_unless_allowed(_manage_outcome(grants, found.target))
        await self._require_group_reach(grants, actor.caller.tenant_id, found.group_id)
        await self._apply(GrantRevocation(actor.caller.tenant_id, grant_id), actor)

    async def issue_key(
        self, actor: CallerAccess, *, owner: Caller, name: str, lifetime: timedelta
    ) -> IssuedKey:
        """Issue a key to a person or service group of the actor's tenant.

        Only the key's hash is stored. The owner is looked up in the actor's tenant,
        whatever tenant ``owner`` names.

        Args:
            actor: The admin.
            owner: User, or service group, the key acts for; taken from the request body.
            name: Key name matching ``KEY_NAME_RE``.
            lifetime: From 1 hour to the environment's maximum: 7 days in dev, else 90.

        Returns:
            The key, with the raw key shown this once.

        Raises:
            UnknownReferenceError: The owner is not in the actor's tenant.
            HarborNotFoundError: The owner holds an ALL grant, or is a user in a group that
                does, and the actor cannot reach it.
        """
        grants = await self._require_tenant_admin(actor)
        check_key_name(name, field="name")
        check_lifetime(lifetime, self._options.environment)
        tenant_owner = Caller(owner.kind, owner.id, actor.caller.tenant_id)
        await self._require_owner_reach(grants, tenant_owner)
        now = self._clock()
        issue, issued = self._new_key(tenant_owner, name, now + lifetime)
        await self._apply(issue, actor, at=now)
        return issued

    async def revoke_key(self, actor: CallerAccess, *, key_id: ApiKeyId, reason: str) -> bool:
        """Revoke a key of the actor's tenant and drop its cached contexts in this process.

        The cache is dropped even when the key was already revoked, as by the CLI or
        another process. Other processes stop accepting it once their cached context
        expires, within the access cache TTL.

        Args:
            actor: The admin.
            key_id: Key to revoke, taken from the path.
            reason: Why, 1 to 256 characters once stripped; stored with the key, never in
                the audit row.

        Returns:
            ``True`` when revoked now, ``False`` when it was already revoked.

        Raises:
            HarborNotFoundError: The key is unknown or in another tenant, or its owner holds
                an ALL grant the actor cannot reach.
        """
        grants = await self._require_tenant_admin(actor)
        stated = bounded(reason, field="reason", longest=MAX_REASON_LENGTH)
        found = await self._store.find_key(actor.caller.tenant_id, key_id)
        if found is None:
            raise _not_found()
        await self._require_owner_reach(grants, found.owner)
        revocation = KeyRevocation(actor.caller.tenant_id, key_id, stated)
        try:
            return await self._apply(revocation, actor)
        finally:
            self._forget_key(key_id)

    async def rotate_key(
        self, actor: CallerAccess, *, key_id: ApiKeyId, grace: timedelta, lifetime: timedelta
    ) -> IssuedKey:
        """Replace a key by a new one for the same owner and name.

        The old key keeps working until ``grace`` has passed or its own expiry comes,
        whichever is earlier; a rotation never extends it. Its cached contexts in this
        process are dropped at once. A key moved from an earlier release
        passes its old owner on, so the new key acts for that owner too.

        Args:
            actor: The admin.
            key_id: Key to replace, taken from the path; it must be unrevoked and unexpired.
            grace: Longest the old key keeps working, from 0 to 7 days.
            lifetime: Lifetime of the new key, from 1 hour to the environment's maximum.

        Returns:
            The new key, with the raw key shown this once.

        Raises:
            HarborNotFoundError: The key is unknown, in another tenant, revoked or expired, or
                its owner holds an ALL grant the actor cannot reach.
        """
        grants = await self._require_tenant_admin(actor)
        check_grace(grace)
        check_lifetime(lifetime, self._options.environment)
        tenant = actor.caller.tenant_id
        old = await self._store.find_key(tenant, key_id)
        if old is None:
            raise _not_found()
        await self._require_owner_reach(grants, old.owner)
        now = self._clock()
        issue, issued = self._new_key(
            old.owner, old.name, now + lifetime, legacy_owner=old.legacy_owner
        )
        rotation = KeyRotation(tenant, key_id, issue, grace_ends_at=now + grace)
        try:
            await self._apply(rotation, actor, at=now, path_fields=_ROTATED_KEY_PATH_FIELDS)
        finally:
            self._forget_key(key_id)
        return issued

    async def explain(
        self, actor: CallerAccess, *, user_id: UserId, document_id: DocumentId
    ) -> AccessExplanation:
        """Tell whether a user of the actor's tenant may read a document, and why.

        The user's grants and the document's labels and ACTIVE version are read fresh.

        Args:
            actor: The admin.
            user_id: User to explain, taken from the path.
            document_id: Document to explain, taken from the path.

        Returns:
            The decision, the deciding grant or refusal reason, and the document's labels.

        Raises:
            HarborNotFoundError: The user or the document is unknown or in another tenant,
                or the user holds an ALL grant the actor cannot reach.
        """
        grants = await self._require_tenant_admin(actor)
        tenant = actor.caller.tenant_id
        if not await self._store.has_user(tenant, user_id):
            raise _not_found()
        return await self._explain(grants, Caller(CallerKind.USER, user_id, tenant), document_id)

    async def explain_key(
        self, actor: CallerAccess, *, key_id: ApiKeyId, document_id: DocumentId
    ) -> AccessExplanation:
        """Tell whether a key of the actor's tenant may read a document, and why.

        A live key reads what the user or group it acts for may read. A key that is revoked,
        expired or issued for another environment reads nothing here, with the reason
        ``KEY_NOT_LIVE``. Raises as ``explain`` does,
        with the key in the user's place.
        """
        grants = await self._require_tenant_admin(actor)
        key = await self._store.find_key(actor.caller.tenant_id, key_id)
        if key is None:
            raise _not_found()
        owner = await self._explain(grants, key.owner, document_id)
        return key_explanation(key, owner, environment=self._options.environment, now=self._clock())

    async def _explain(
        self, grants: Sequence[Grant], subject: Caller, document_id: DocumentId
    ) -> AccessExplanation:
        """Explain a document for a user or group, read fresh; ``grants`` are the actor's."""
        _, subject_grants = await self._reader.caller_grants(subject)
        if not _is_all_admin(grants) and _any_all_grant(subject_grants):
            raise _not_found()
        facts = (await self._reader.document_facts([document_id])).get(document_id)
        if facts is None or facts.labels.tenant_id != subject.tenant_id:
            raise _not_found()
        return explanation(subject_grants, facts)

    async def list_users(
        self, actor: CallerAccess, *, limit: int, cursor: str | None
    ) -> AdminPage[UserRecord]:
        """List the users of the actor's tenant by user ID.

        Args:
            actor: The admin.
            limit: Page size, from 1 to ``MAX_ADMIN_PAGE_LIMIT``.
            cursor: Last user ID of the previous page, or ``None`` for the first page.

        Returns:
            One page, with ``next_cursor`` set when more users follow.
        """
        await self._require_tenant_admin(actor)
        after = page_after(limit, cursor, _USER_CURSOR_RE)
        return await self._store.list_users(actor.caller.tenant_id, limit=limit, after=after)

    async def list_groups(
        self, actor: CallerAccess, *, limit: int, cursor: str | None
    ) -> AdminPage[GroupRecord]:
        """List the groups of the actor's tenant by group ID.

        Args:
            actor: The admin.
            limit: Page size, from 1 to ``MAX_ADMIN_PAGE_LIMIT``.
            cursor: Last group ID of the previous page, or ``None`` for the first page.

        Returns:
            One page, with ``next_cursor`` set when more groups follow.
        """
        await self._require_tenant_admin(actor)
        after = page_after(limit, cursor, _GROUP_CURSOR_RE)
        return await self._store.list_groups(actor.caller.tenant_id, limit=limit, after=after)

    async def list_members(
        self, actor: CallerAccess, *, group_id: GroupId, limit: int, cursor: str | None
    ) -> AdminPage[UserRecord]:
        """List the members of a group of the actor's tenant by user ID.

        Args:
            actor: The admin.
            group_id: Group whose members to list, taken from the path.
            limit: Page size, from 1 to ``MAX_ADMIN_PAGE_LIMIT``.
            cursor: Last user ID of the previous page, or ``None`` for the first page.

        Returns:
            One page, with ``next_cursor`` set when more members follow.

        Raises:
            HarborNotFoundError: The group is unknown, in another tenant, or holds an ALL
                grant the actor cannot reach.
        """
        grants = await self._require_tenant_admin(actor)
        after = page_after(limit, cursor, _USER_CURSOR_RE)
        await self._require_group_reach(grants, actor.caller.tenant_id, group_id)
        with _path_ids_not_found(_GROUP_PATH_FIELDS):
            page = await self._store.list_members(
                actor.caller.tenant_id, group_id, limit=limit, after=after
            )
        return page

    async def list_grants(
        self, actor: CallerAccess, *, group_id: GroupId | None, limit: int, cursor: str | None
    ) -> AdminPage[Grant]:
        """List the grants of the actor's tenant that the actor's admin grants cover.

        Grants of a group holding an ALL grant are listed only to an ALL admin. Store pages
        are read at ``MAX_ADMIN_PAGE_LIMIT`` until the page is full or the grants run out,
        so a page is short only at the end. Each group on the way costs one lookup of its
        grants, unless the actor is an ALL admin.

        Args:
            actor: Caller with at least one admin grant in its tenant.
            group_id: Only the grants of this group, or ``None`` for every group.
            limit: Page size, from 1 to ``MAX_ADMIN_PAGE_LIMIT``.
            cursor: Last grant ID of the previous page, or ``None`` for the first page.

        Returns:
            One page by grant ID, with ``next_cursor`` set when more covered grants may follow.

        Raises:
            HarborAuthError: The actor holds no admin grant in its tenant (``forbidden``).
            HarborAuthorizationUnavailableError: A store page's cursor does not move past the
                previous one.
        """
        admin_targets = await self._admin_targets(actor)
        after = page_after(limit, cursor, _GRANT_CURSOR_RE)
        tenant = actor.caller.tenant_id
        visible = _VisibleGrants(self._reader, tenant, admin_targets)
        listed: list[Grant] = []
        async with aclosing(self._store_grants(tenant, group_id, after)) as rows:
            async for grant, rows_follow in rows:
                if not await visible.shows(grant):
                    continue
                listed.append(grant)
                if len(listed) == limit:
                    return AdminPage(tuple(listed), grant.grant_id if rows_follow else None)
        return AdminPage(tuple(listed), None)

    async def list_keys(
        self, actor: CallerAccess, *, limit: int, cursor: str | None
    ) -> AdminPage[KeyRecord]:
        """List the keys of the actor's tenant by key ID, without secrets.

        Args:
            actor: The admin.
            limit: Page size, from 1 to ``MAX_ADMIN_PAGE_LIMIT``.
            cursor: Last key ID of the previous page, or ``None`` for the first page.

        Returns:
            One page, with ``next_cursor`` set when more keys follow.
        """
        await self._require_tenant_admin(actor)
        after = page_after(limit, cursor, _KEY_CURSOR_RE)
        return await self._store.list_keys(actor.caller.tenant_id, limit=limit, after=after)

    async def _fresh_grants(self, actor: CallerAccess) -> Sequence[Grant]:
        """Read the actor's grants from the store, never from its cached context."""
        _, grants = await self._reader.caller_grants(actor.caller)
        return grants

    async def _require_tenant_admin(self, actor: CallerAccess) -> Sequence[Grant]:
        """Fail unless the actor's fresh grants cover its whole tenant as admin; return them."""
        grants = await self._fresh_grants(actor)
        _raise_unless_allowed(_manage_outcome(grants, ResourceRef(actor.caller.tenant_id)))
        return grants

    async def _require_group_reach(
        self, grants: Sequence[Grant], tenant_id: TenantId, group_id: GroupId
    ) -> None:
        """Answer not found for a group holding an ALL grant, unless the actor is an ALL admin."""
        await self._require_owner_reach(grants, _group_principal(tenant_id, group_id))

    async def _require_owner_reach(self, grants: Sequence[Grant], owner: Caller) -> None:
        """Answer not found for a principal holding an ALL grant, unless the actor is an ALL admin.

        A group holds its own grants, and a user holds those of every group it is in. One
        fresh read of the principal's grants decides.
        """
        if not _is_all_admin(grants) and await _holds_all_grant(self._reader, owner):
            raise _not_found()

    async def _store_grants(
        self, tenant_id: TenantId, group_id: GroupId | None, after: str | None
    ) -> AsyncGenerator[tuple[Grant, bool]]:
        """Yield the tenant's grants after ``after``, each with whether more rows follow it.

        Args:
            tenant_id: Tenant whose grants to read.
            group_id: Only the grants of this group, or ``None`` for every group.
            after: Grant ID to read after, exclusive; ``None`` for the first grant.

        Yields:
            tuple[Grant, bool]: Each grant by ID, and whether the store holds more rows
            after it.

        Raises:
            HarborAuthorizationUnavailableError: A store page's cursor does not move past the
                previous one, which would otherwise read the store forever.
        """
        while True:
            page = await self._store.list_grants(
                tenant_id, group_id=group_id, limit=MAX_ADMIN_PAGE_LIMIT, after=after
            )
            if page.next_cursor is not None and after is not None and page.next_cursor <= after:
                raise HarborAuthorizationUnavailableError(_STUCK_PAGE_MESSAGE)
            for index, grant in enumerate(page.items):
                yield grant, index + 1 < len(page.items) or page.next_cursor is not None
            if page.next_cursor is None:
                return
            after = page.next_cursor

    async def _admin_targets(self, actor: CallerAccess) -> tuple[ResourceRef, ...]:
        """Return what the actor's fresh admin grants in its tenant cover, or fail with 403."""
        tenant = actor.caller.tenant_id
        targets = tuple(
            grant.target
            for grant in await self._fresh_grants(actor)
            if grant.role is GrantRole.ADMIN and grant.target.tenant_id == tenant
        )
        if not targets:
            raise _forbidden()
        return targets

    async def _apply(
        self,
        change: AccessChange,
        actor: CallerAccess,
        *,
        at: datetime | None = None,
        path_fields: frozenset[str] = _NO_PATH_FIELDS,
    ) -> bool:
        """Apply and audit one change as the actor, at ``at`` or now.

        A store error about an ID taken from the path, named by ``path_fields``, becomes
        the one not-found error.
        """
        when = self._clock() if at is None else at
        with _path_ids_not_found(path_fields):
            applied = await self._store.apply(change, actor=_audit_actor(actor), at=when)
        return applied

    async def _tenant_admin_by_email(self, tenant_id: TenantId, email: str) -> Caller:
        """Return the tenant's user with this email who may manage the whole tenant.

        Anything else is the one not-found error, so the answer never tells an existing
        user without that grant from an unknown email.
        """
        user = await self._store.find_user_by_email(tenant_id, email)
        if user is None:
            raise _not_found()
        admin = Caller(CallerKind.USER, user.user_id, tenant_id)
        _, grants = await self._reader.caller_grants(admin)
        if _manage_outcome(grants, ResourceRef(tenant_id)) is not ActionOutcome.ALLOWED:
            raise _not_found()
        return admin

    def _new_key(
        self, owner: Caller, name: str, expires_at: datetime, *, legacy_owner: str | None = None
    ) -> tuple[KeyIssue, IssuedKey]:
        """Generate a key: the row to store, with its hash, and the raw key to show once."""
        generated = generate_key(self._options.environment)
        key_id = ApiKeyId(generated.key_id)
        issue = KeyIssue(
            key_id=key_id,
            owner=owner,
            name=name,
            environment=self._options.environment,
            expires_at=expires_at,
            secret_hash=generated.secret_hash,
            legacy_owner=legacy_owner,
        )
        issued = IssuedKey(
            key_id=key_id,
            owner=owner,
            name=name,
            expires_at=expires_at,
            raw_key=generated.raw_key,
        )
        return issue, issued


def _not_found() -> HarborNotFoundError:
    """Build the one not-found error, the same for a missing and an unreachable item."""
    return HarborNotFoundError(NOT_FOUND_MESSAGE)


def _forbidden() -> HarborAuthError:
    """Build the error for a role that is too low."""
    return HarborAuthError(FORBIDDEN_MESSAGE, forbidden=True)


def _audit_actor(actor: CallerAccess) -> AuditActor:
    """Return who the audit row names: the actor's principal and key."""
    return AuditActor(actor.caller.principal_id, actor.key_id)


@contextmanager
def _path_ids_not_found(path_fields: frozenset[str]) -> Iterator[None]:
    """Turn a store error about an ID taken from the path into the one not-found error.

    The store's not-found error is replaced, and so is an unknown reference whose field is
    one of ``path_fields``. Neither is chained, so nothing tells unknown from foreign.
    """
    try:
        yield
    except HarborNotFoundError:
        raise _not_found() from None
    except UnknownReferenceError as error:
        if error.details.get("field") not in path_fields:
            raise
        raise _not_found() from None


def _manage_outcome(grants: Sequence[Grant], target: ResourceRef) -> ActionOutcome:
    """Decide whether the grants let the actor manage access on ``target``.

    An all-tenants target, which only an existing ALL grant has, is managed only by an
    all-tenants admin. Anyone else gets not found, as ``list_grants`` never shows it to them.
    """
    if not target.all_tenants:
        return action_outcome(grants, Action.MANAGE_ACCESS, target)
    if _is_all_admin(grants):
        return ActionOutcome.ALLOWED
    return ActionOutcome.NOT_FOUND


def _is_all_admin(grants: Sequence[Grant]) -> bool:
    """Tell whether the grants include an admin grant on all tenants."""
    return any(grant.role is GrantRole.ADMIN and grant.target.all_tenants for grant in grants)


def _group_principal(tenant_id: TenantId, group_id: GroupId) -> Caller:
    """Return a group as a principal: a service caller acting as the group."""
    return Caller(CallerKind.SERVICE, group_id, tenant_id)


async def _holds_all_grant(reader: PermissionReader, principal: Caller) -> bool:
    """Tell whether a principal holds any ALL grant, read fresh.

    An unknown user or group holds none.
    """
    _, held = await reader.caller_grants(principal)
    return _any_all_grant(held)


def _any_all_grant(grants: Sequence[Grant]) -> bool:
    """Tell whether any of the grants spans all tenants."""
    return any(grant.target.all_tenants for grant in grants)


class _VisibleGrants:
    """Decides which grants an admin may list, looking up each group's ALL grants once.

    Args:
        reader: Permission store to read group grants from.
        tenant_id: The actor's tenant.
        admin_targets: What the actor's admin grants cover.
    """

    def __init__(
        self,
        reader: PermissionReader,
        tenant_id: TenantId,
        admin_targets: Sequence[ResourceRef],
    ) -> None:
        self._reader = reader
        self._tenant_id = tenant_id
        self._admin_targets = admin_targets
        self._all_admin = any(target.all_tenants for target in admin_targets)
        self._beyond_reach: dict[GroupId, bool] = {}

    async def shows(self, grant: Grant) -> bool:
        """Tell whether the admin may see ``grant``."""
        if not _is_covered(grant, self._admin_targets):
            return False
        if self._all_admin:
            return True
        if grant.group_id not in self._beyond_reach:
            self._beyond_reach[grant.group_id] = await _holds_all_grant(
                self._reader, _group_principal(self._tenant_id, grant.group_id)
            )
        return not self._beyond_reach[grant.group_id]


def _raise_unless_allowed(outcome: ActionOutcome) -> None:
    """Raise the error for an outcome that is not ``ALLOWED``."""
    match outcome:
        case ActionOutcome.ALLOWED:
            return
        case ActionOutcome.NOT_FOUND:
            raise _not_found()
        case ActionOutcome.FORBIDDEN:
            raise _forbidden()
        case _:
            assert_never(outcome)


def _is_covered(grant: Grant, admin_targets: Sequence[ResourceRef]) -> bool:
    """Tell whether one of the admin targets covers the grant's target."""
    return any(covers(target, grant.target) for target in admin_targets)
