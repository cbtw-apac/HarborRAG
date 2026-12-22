"""The canary reset, which puts the test tenants back to the corpus's definition.

The guard refuses outside dev, on any tenant that is not a corpus test tenant, and when a
tenant holds a source the corpus does not name, all before the first write. Every access
change goes through ``AccessAdminService`` as the tenant's admin. Only that admin's own key
is issued by the system, through ``bootstrap_admin`` or ``reissue_admin_key``. The admin's
own group and grant are restored before anything is removed, so the reset never takes away
the rights it acts with. Raw keys are returned as ``SecretStr``, never logged and never
written anywhere.

Typical usage example:

    tools = CanaryResetTools(admin=admin_service, access=access_service, sink=sink)
    result = await reset_canary_corpus(tools, environment="dev", operator="cli:alex")
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, fields
from functools import partial
from types import MappingProxyType
from typing import Protocol

from pydantic import SecretStr

from harborrag_core.contracts.errors import (
    CanaryRefusal,
    CanaryResetRefusedError,
    HarborAlreadyExistsError,
    HarborNotFoundError,
)
from harborrag_core.observability.log_events import log_event
from harborrag_core.ports.canary import CanarySourceSink, SinkSource
from harborrag_core.schemas.ids import ApiKeyId, GroupId, ProjectId, SourceId, TenantId, UserId
from harborrag_core.security.access_admin import MAX_ADMIN_PAGE_LIMIT, AdminPage, IssuedKey
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CanaryAdmin,
    CanaryCorpus,
    CanaryDocument,
    CanaryGrant,
    CanaryKey,
    CanaryProject,
    CanarySource,
    is_test_tenant,
)
from harborrag_core.security.grants import (
    Caller,
    CallerAccess,
    CallerKind,
    Grant,
    GrantRole,
    ResourceRef,
)

from .access_admin_service import AccessAdminService, BootstrapRequest
from .access_service import AccessService
from .api_key_service import MAX_LIFETIME

logger = logging.getLogger("harborrag.engine.security.canary_reset")

CANARY_ADMIN_KEY_NAME = "canary-admin"
"""Name of the key each tenant's admin acts through during and after a reset."""
REVOCATION_REASON = "canary reset"
"""Reason stored with every key the reset revokes."""
FAILED_RUN_REVOCATION_REASON = "canary reset failed"
"""Reason stored with each key a failed reset revokes because it issued that key."""
UNREVOKED_KEYS_NOTE = "keys this canary reset issued could not be revoked"
"""Fixed part of the note on a failed reset's error that counts the keys still live."""
RESET_ENVIRONMENT = "dev"
"""The only environment the reset runs in."""
_KEY_LIFETIME = MAX_LIFETIME[RESET_ENVIRONMENT]
_TENANT_DONE_EVENT = "canary_reset.tenant_done"
_KEY_NOT_REVOKED_EVENT = "canary_reset.key_not_revoked"

type _GrantKey = tuple[GroupId, ResourceRef, GrantRole]
"""What makes two grants the same for the reset: group, target and role."""


class _KeyNotRevokedError(Exception):
    """A key a failed run issued is still live.

    Its cause is the error that stopped the revocation.
    """


@dataclass(frozen=True)
class CanaryResetTools:
    """What the canary reset acts through.

    Attributes:
        admin: Admin service every access change goes through.
        access: Resolves the acting admin's key, as it does for any caller.
        sink: Where the corpus's projects, sources and documents are written.
    """

    admin: AccessAdminService
    access: AccessService
    sink: CanarySourceSink


@dataclass(frozen=True)
class CanarySnapshot:
    """The access and source state of the reset tenants, by name only.

    It holds no IDs, secrets, times, audit rows or revoked keys, so two resets of the same
    definition give equal snapshots.

    Attributes:
        users: Email of every user.
        groups: Tenant and name of every group.
        memberships: Tenant, group name and member email of every membership.
        grants: Tenant, group name, project key, source key and role of every grant. A key
            is ``None`` where the grant names no project or source.
        active_keys: Tenant, owner and name of every unrevoked key. The owner is
            ``user:<email>`` or ``group:<name>``.
        sources: Tenant, project key and source key of every source the sink holds.
    """

    users: frozenset[str]
    groups: frozenset[tuple[str, str]]
    memberships: frozenset[tuple[str, str, str]]
    grants: frozenset[tuple[str, str, str | None, str | None, str]]
    active_keys: frozenset[tuple[str, str, str]]
    sources: frozenset[tuple[str, str, str]]

    def digest(self) -> str:
        """Return the SHA-256 hex digest of the snapshot's canonical JSON.

        The JSON object maps each field name to a list of the field's items, sorted by
        each item's own JSON text. Keys are sorted and no spaces separate items.
        """
        canonical = {
            field.name: sorted(getattr(self, field.name), key=json.dumps) for field in fields(self)
        }
        text = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class CanaryResetResult:
    """What one canary reset produced.

    Attributes:
        keys: Raw key of each corpus key, by corpus key name; shown once, never stored.
        admin_keys: Raw key of each reset tenant's acting admin, by tenant.
        project_ids: ID the sink gave each corpus project, by project key.
        source_ids: ID the sink gave each corpus source, by source key.
        snapshot: The end state, to compare two resets with.
    """

    keys: Mapping[str, SecretStr]
    admin_keys: Mapping[TenantId, SecretStr]
    project_ids: Mapping[str, ProjectId]
    source_ids: Mapping[str, SourceId]
    snapshot: CanarySnapshot


@dataclass(frozen=True)
class _TenantDefinition:
    """What the corpus names in one tenant, its admin group, grant and member included.

    Attributes:
        tenant_id: The tenant.
        admin: The admin the reset bootstraps and acts as.
        projects: Corpus projects of the tenant.
        sources: Corpus sources of those projects.
        extra_sources: Extra sources the reset removes.
        users: Display name of each named user, by email.
        groups: Names of the named groups.
        memberships: Group name and email of each named membership.
        grants: Named grants, the admin group's tenant admin grant first.
        keys: Corpus keys of the tenant.
        documents: Documents of the corpus sources.
    """

    tenant_id: TenantId
    admin: CanaryAdmin
    projects: tuple[CanaryProject, ...]
    sources: tuple[CanarySource, ...]
    extra_sources: tuple[CanarySource, ...]
    users: Mapping[str, str]
    groups: tuple[str, ...]
    memberships: tuple[tuple[str, str], ...]
    grants: tuple[CanaryGrant, ...]
    keys: tuple[CanaryKey, ...]
    documents: tuple[CanaryDocument, ...]


@dataclass(frozen=True)
class _Resources:
    """The IDs the sink gave a tenant's corpus projects and sources.

    Attributes:
        project_ids: Project ID by project key.
        sources: Source with its IDs, by source key.
    """

    project_ids: Mapping[str, ProjectId]
    sources: Mapping[str, SinkSource]


@dataclass(frozen=True)
class _People:
    """The IDs of a tenant's named users, groups and memberships.

    Attributes:
        user_ids: User ID by email.
        group_ids: Group ID by group name.
        memberships: Group and user of each named membership.
    """

    user_ids: Mapping[str, UserId]
    group_ids: Mapping[str, GroupId]
    memberships: frozenset[tuple[GroupId, UserId]]


@dataclass(frozen=True)
class _TenantReset:
    """What resetting one tenant produced.

    Attributes:
        tenant_id: The tenant.
        keys: Raw key of each corpus key of the tenant, by corpus key name.
        admin_key: Raw key of the acting admin.
        resources: The sink's IDs of the tenant's projects and sources.
        snapshot: The tenant's end state.
    """

    tenant_id: TenantId
    keys: Mapping[str, SecretStr]
    admin_key: SecretStr
    resources: _Resources
    snapshot: CanarySnapshot


@dataclass(frozen=True)
class _RunKeys:
    """The keys this run issued in one tenant, and the key of the admin that revokes them.

    Attributes:
        tenant_id: The tenant the keys belong to.
        admin_key: The acting admin's raw key, which resolves the admin that revokes.
        key_ids: IDs of the keys issued, the acting admin's first.
    """

    tenant_id: TenantId
    admin_key: SecretStr
    key_ids: list[ApiKeyId]


class _PageFetch[T](Protocol):
    """One page of an admin listing, read after ``cursor``."""

    def __call__(self, *, cursor: str | None) -> Awaitable[AdminPage[T]]:
        """Return the page after ``cursor``, or the first page for ``None``."""
        ...


def check_reset_allowed(
    corpus: CanaryCorpus, tenants: Collection[str], *, environment: str
) -> tuple[TenantId, ...]:
    """Refuse a reset outside dev, or of a tenant that is not a corpus test tenant.

    Reads and writes nothing.

    Args:
        corpus: The definition the reset restores.
        tenants: Tenants to reset.
        environment: Environment the reset would run in.

    Returns:
        The tenants in the order given, without duplicates.

    Raises:
        CanaryResetRefusedError: The environment is not ``dev`` (``NOT_DEV``), or a tenant
            lacks the test prefix or is not a corpus tenant (``NOT_A_TEST_TENANT``).
    """
    if environment != RESET_ENVIRONMENT:
        raise CanaryResetRefusedError(CanaryRefusal.NOT_DEV)
    for tenant_id in tenants:
        if not is_test_tenant(tenant_id, corpus):
            raise CanaryResetRefusedError(CanaryRefusal.NOT_A_TEST_TENANT, tenant_id=tenant_id)
    return tuple(TenantId(tenant_id) for tenant_id in dict.fromkeys(tenants))


async def reset_canary_corpus(
    tools: CanaryResetTools,
    *,
    environment: str,
    operator: str,
    corpus: CanaryCorpus = CANARY_CORPUS,
    tenants: Collection[str] | None = None,
) -> CanaryResetResult:
    """Restore the test tenants' users, groups, grants, keys and sources to the corpus.

    The guard runs first: ``check_reset_allowed``, then a read of every tenant's sources,
    where any source outside the corpus's sources and extra sources refuses the whole
    reset. Nothing is written before both pass. A corpus that does not name exactly one
    admin per reset tenant raises ``ValueError`` at the same point. Then, tenant by tenant,
    the reset:

    1. bootstraps the corpus admin, or gives that admin a new key once it exists;
    2. ensures the corpus projects and sources in the sink;
    3. adds the named users, groups, members and grants as that admin, its own group and
       grant first, then removes or revokes every other membership and grant;
    4. removes the extra sources, after their grants are revoked;
    5. revokes every other key and issues one key per corpus key, each for 7 days;
    6. ingests each corpus source's documents.

    Running it again gives an equal snapshot. If any step fails, the reset revokes every
    key this run issued, in every tenant, because its raw value is lost, and the error
    goes on. A key it cannot revoke stays live until the next reset, and a note on the
    error says how many. The failing tenant is then half reset. Tenants before it keep
    their reset users, groups and grants. The next reset finishes the job.

    Args:
        tools: The admin service, access service and sink to act through.
        environment: Environment the reset runs in; only ``dev`` is allowed.
        operator: Who runs the reset, 1 to 143 characters once stripped. The audit rows of
            the admin's key name ``system:bootstrap:<operator>``.
        corpus: The definition to restore.
        tenants: Tenants to reset, or ``None`` for every corpus tenant.

    Returns:
        The raw keys, the sink's IDs and the end state.

    Raises:
        CanaryResetRefusedError: The guard refused, and nothing was written; or
            ``NO_ACTING_ADMIN``: a tenant's corpus admin holds no admin grant on the whole
            tenant, and nothing was written to that tenant. Keys issued for earlier
            tenants are revoked.
        HarborInUseError: The sink refused to remove an extra source that something still
            depends on.
        HarborUnavailableError: The permission store or the sink could not be reached.
        HarborError: The sink's ingestion failed; the message names the source key.
    """
    named = [tenant.tenant_id for tenant in corpus.tenants] if tenants is None else tenants
    tenant_ids = check_reset_allowed(corpus, named, environment=environment)
    definitions = [_definition(corpus, tenant_id) for tenant_id in tenant_ids]
    await check_canary_sources(tools.sink, corpus, tenant_ids)
    issued: list[_RunKeys] = []
    try:
        resets = [
            await _reset_tenant(tools, definition, issued, operator=operator)
            for definition in definitions
        ]
    except Exception as failure:
        await _revoke_run_keys(tools, issued, failure)
        raise
    return CanaryResetResult(
        keys=MappingProxyType({name: raw for reset in resets for name, raw in reset.keys.items()}),
        admin_keys=MappingProxyType({reset.tenant_id: reset.admin_key for reset in resets}),
        project_ids=MappingProxyType(
            {key: pid for reset in resets for key, pid in reset.resources.project_ids.items()}
        ),
        source_ids=MappingProxyType(
            {
                key: source.source_id
                for reset in resets
                for key, source in reset.resources.sources.items()
            }
        ),
        snapshot=_union([reset.snapshot for reset in resets]),
    )


def _definition(corpus: CanaryCorpus, tenant_id: TenantId) -> _TenantDefinition:
    """Collect what the corpus names in one tenant, with its admin's group and grant.

    A corpus that does not name exactly one admin for the tenant raises ``ValueError``.
    """
    admins = [admin for admin in corpus.admins if admin.tenant_id == tenant_id]
    if len(admins) != 1:
        raise ValueError(f"the canary corpus must name one admin for tenant {tenant_id}")
    admin = admins[0]
    keys = tuple(key for key in corpus.keys if key.tenant_id == tenant_id)
    people = [(key, key.email) for key in keys if key.kind is CallerKind.USER and key.email]
    sources = _sources_in(corpus, corpus.sources, tenant_id)
    source_keys = {source.key for source in sources}
    admin_grant = CanaryGrant(admin.group_name, GrantRole.ADMIN, tenant_id)
    tenant_grants = [grant for grant in corpus.grants if grant.tenant_id == tenant_id]
    return _TenantDefinition(
        tenant_id=tenant_id,
        admin=admin,
        projects=tuple(project for project in corpus.projects if project.tenant_id == tenant_id),
        sources=sources,
        extra_sources=_sources_in(corpus, corpus.extra_sources, tenant_id),
        users=MappingProxyType(
            {admin.email: admin.name} | {email: key.name for key, email in people}
        ),
        groups=tuple(
            dict.fromkeys(
                [group.name for group in corpus.groups if group.tenant_id == tenant_id]
                + [admin.group_name]
            )
        ),
        memberships=tuple(
            dict.fromkeys(
                [(admin.group_name, admin.email)]
                + [(group, email) for key, email in people for group in key.group_names]
            )
        ),
        grants=tuple(dict.fromkeys([admin_grant, *tenant_grants])),
        keys=keys,
        documents=tuple(doc for doc in corpus.documents if doc.source_key in source_keys),
    )


def _sources_in(
    corpus: CanaryCorpus, sources: Sequence[CanarySource], tenant_id: TenantId
) -> tuple[CanarySource, ...]:
    """Return the sources whose project belongs to the tenant."""
    return tuple(
        source for source in sources if corpus.project(source.project_key).tenant_id == tenant_id
    )


async def check_canary_sources(
    sink: CanarySourceSink, corpus: CanaryCorpus, tenants: Collection[TenantId]
) -> None:
    """Check ownership in every selected tenant before any repair or access change.

    Args:
        sink: Source inventory for the stack being reset.
        corpus: Definition of the allowed project and connection pairs.
        tenants: Test tenants accepted by the environment guard.

    Raises:
        CanaryResetRefusedError: A connection belongs to a different project or has
            a name outside the corpus.
    """
    for tenant_id in tenants:
        known = {
            (source.project_key, source.key)
            for source in _sources_in(corpus, (*corpus.sources, *corpus.extra_sources), tenant_id)
        }
        held = await sink.sources(tenant_id)
        foreign = sorted(
            source.source_key
            for source in held
            if (source.project_key or source.project_id, source.source_key) not in known
        )
        if foreign:
            raise CanaryResetRefusedError(
                CanaryRefusal.FOREIGN_SOURCE, tenant_id=tenant_id, source_key=foreign[0]
            )


async def _reset_tenant(
    tools: CanaryResetTools,
    definition: _TenantDefinition,
    issued: list[_RunKeys],
    *,
    operator: str,
) -> _TenantReset:
    """Reset one tenant once the guard has passed, acting as its corpus admin.

    The admin's key comes first, before anything is written to the tenant. It is added to
    ``issued`` as soon as it is issued, before its own lookup, and so is each later key, so
    a failure anywhere in the run, that lookup included, can revoke them.
    """
    issued_key = await _admin_key(tools.admin, _admin_request(definition.admin, operator))
    admin_key = SecretStr(issued_key.raw_key)
    run = _RunKeys(definition.tenant_id, admin_key, [issued_key.key_id])
    issued.append(run)
    actor = await tools.access.context_for_key(issued_key.raw_key)
    return await _reconcile_tenant(tools, definition, actor, admin_key, run.key_ids)


async def _reconcile_tenant(
    tools: CanaryResetTools,
    definition: _TenantDefinition,
    actor: CallerAccess,
    admin_key: SecretStr,
    run_keys: list[ApiKeyId],
) -> _TenantReset:
    """Write the tenant's definition as the admin, then log its counts.

    Every named member and grant is in place, the admin's own group and grant first,
    before anything is removed or revoked, so the acting admin never loses its rights.
    Each key issued is added to ``run_keys``.
    """
    tenant_id = definition.tenant_id
    resources = await _ensure_resources(tools.sink, definition)
    people = await _add_named_people(tools.admin, actor, definition)
    wanted = _wanted_grants(definition, people, resources)
    grants_replaced = await _add_named_grants(tools.admin, actor, wanted)
    members_removed = await _remove_unnamed_members(tools.admin, actor, people.memberships)
    grants_revoked = await _revoke_unnamed_grants(tools.admin, actor, wanted)
    sources_removed = await _remove_extra_sources(tools.sink, definition, resources)
    keys_revoked = await _revoke_other_keys(tools.admin, actor)
    keys = await _issue_corpus_keys(tools.admin, actor, definition, people, run_keys)
    await _ingest(tools.sink, definition, resources)
    snapshot = await _snapshot(tools, actor, resources)
    logger.info(
        _TENANT_DONE_EVENT,
        extra={
            "tenant_id": tenant_id,
            "members_removed": members_removed,
            "grants_replaced": grants_replaced,
            "grants_revoked": grants_revoked,
            "sources_removed": sources_removed,
            "keys_revoked": keys_revoked,
            "keys_issued": len(keys),
            "sources_ingested": len(definition.sources),
        },
    )
    return _TenantReset(tenant_id, keys, admin_key, resources, snapshot)


async def _revoke_run_keys(
    tools: CanaryResetTools, issued: Sequence[_RunKeys], failure: Exception
) -> None:
    """Revoke every key a failed run issued, in every tenant, each acting admin's last.

    Their raw keys are lost with the failed run. A key whose revocation fails for any
    reason, such as a store outage or an acting admin key that does not resolve, is left
    to the next reset, and the other keys are still revoked. A note on ``failure`` says
    how many keys are left.
    """
    left = 0
    for run in issued:
        for key_id in reversed(run.key_ids):
            try:
                await _revoke_failed_run_key(tools, run, key_id)
            except _KeyNotRevokedError:
                left += 1
    if left:
        failure.add_note(f"{left} {UNREVOKED_KEYS_NOTE}; the next reset revokes them")


async def _revoke_failed_run_key(tools: CanaryResetTools, run: _RunKeys, key_id: ApiKeyId) -> None:
    """Revoke one key a failed run issued, logging its ID and the error's type on failure.

    The acting admin is resolved from its key each time, so a key whose first lookup
    failed is still revoked once a lookup works.

    Args:
        tools: The admin and access services the reset acts through.
        run: The tenant's issued keys and its acting admin's key.
        key_id: The key to revoke.

    Raises:
        _KeyNotRevokedError: The key is still live, whatever error stopped the revocation.
    """
    try:
        actor = await tools.access.context_for_key(run.admin_key.get_secret_value())
        await tools.admin.revoke_key(actor, key_id=key_id, reason=FAILED_RUN_REVOCATION_REASON)
    except Exception as error:
        log_event(
            logger,
            _KEY_NOT_REVOKED_EVENT,
            level=logging.WARNING,
            tenant_id=run.tenant_id,
            key_id=key_id,
            error_type=type(error).__name__,
        )
        raise _KeyNotRevokedError from error


async def _ensure_resources(sink: CanarySourceSink, definition: _TenantDefinition) -> _Resources:
    """Ensure the tenant's corpus projects, then its corpus sources, in the sink."""
    project_ids = {
        project.key: await sink.ensure_project(project) for project in definition.projects
    }
    sources = {
        source.key: await sink.ensure_source(source, tenant_id=definition.tenant_id)
        for source in definition.sources
    }
    return _Resources(MappingProxyType(project_ids), MappingProxyType(sources))


def _admin_request(admin: CanaryAdmin, operator: str) -> BootstrapRequest:
    """Return the corpus admin's bootstrap, which also names that admin for a new key."""
    return BootstrapRequest(
        tenant_id=TenantId(admin.tenant_id),
        email=admin.email,
        display_name=admin.name,
        operator=operator,
        key_name=CANARY_ADMIN_KEY_NAME,
        lifetime=_KEY_LIFETIME,
        group_name=admin.group_name,
    )


async def _admin_key(admin: AccessAdminService, request: BootstrapRequest) -> IssuedKey:
    """Bootstrap the tenant's admin, or give that admin a new key if it already exists."""
    try:
        bootstrapped = await admin.bootstrap_admin(request, deliver=_deliver_nowhere)
    except HarborAlreadyExistsError:
        return await _reissued_admin_key(admin, request)
    return bootstrapped.key


async def _reissued_admin_key(admin: AccessAdminService, request: BootstrapRequest) -> IssuedKey:
    """Give the existing corpus admin a new key, or refuse with ``NO_ACTING_ADMIN``.

    The refusal comes when the admin holds no admin grant on the whole tenant, and a
    refused reissue writes nothing.
    """
    try:
        return await admin.reissue_admin_key(request, deliver=_deliver_nowhere)
    except HarborNotFoundError as missing:
        raise CanaryResetRefusedError(
            CanaryRefusal.NO_ACTING_ADMIN, tenant_id=request.tenant_id
        ) from missing


async def _deliver_nowhere(issued: IssuedKey) -> None:
    """Deliver the admin key nowhere: the reset returns it and never writes it out."""


async def _add_named_people(
    admin: AccessAdminService, actor: CallerAccess, definition: _TenantDefinition
) -> _People:
    """Add the named users, groups and members that are missing; remove nothing."""
    user_ids = {
        email: await _user(admin, actor, email, name) for email, name in definition.users.items()
    }
    group_ids = {name: await _group(admin, actor, name) for name in definition.groups}
    named = frozenset(
        (group_ids[group], user_ids[email]) for group, email in definition.memberships
    )
    for group_id, user_id in sorted(named):
        await _join(admin, actor, group_id, user_id)
    return _People(MappingProxyType(user_ids), MappingProxyType(group_ids), named)


async def _user(
    admin: AccessAdminService, actor: CallerAccess, email: str, display_name: str
) -> UserId:
    """Add the user, or return the ID of the user who already has this email."""
    try:
        return await admin.add_user(actor, email=email, display_name=display_name)
    except HarborAlreadyExistsError as exists:
        return UserId(_existing_id(exists))


async def _group(admin: AccessAdminService, actor: CallerAccess, name: str) -> GroupId:
    """Create the group, or return the ID of the group that already has this name."""
    try:
        return await admin.create_group(actor, name=name)
    except HarborAlreadyExistsError as exists:
        return GroupId(_existing_id(exists))


async def _join(
    admin: AccessAdminService, actor: CallerAccess, group_id: GroupId, user_id: UserId
) -> None:
    """Add the user to the group; an existing membership is what the reset wants."""
    with suppress(HarborAlreadyExistsError):
        await admin.add_member(actor, group_id=group_id, user_id=user_id)


def _existing_id(exists: HarborAlreadyExistsError) -> str:
    """Return the ID the conflict names, or re-raise a conflict that names none."""
    existing = exists.details.get("existing_id")
    if not isinstance(existing, str):
        raise exists
    return existing


async def _remove_unnamed_members(
    admin: AccessAdminService, actor: CallerAccess, named: frozenset[tuple[GroupId, UserId]]
) -> int:
    """Remove every membership ``named`` lacks from the tenant's groups; count them."""
    removed = 0
    for group in await _every(partial(admin.list_groups, actor, limit=MAX_ADMIN_PAGE_LIMIT)):
        listing = partial(
            admin.list_members, actor, group_id=group.group_id, limit=MAX_ADMIN_PAGE_LIMIT
        )
        for member in await _every(listing):
            if (group.group_id, member.user_id) not in named:
                await admin.remove_member(actor, group_id=group.group_id, user_id=member.user_id)
                removed += 1
    return removed


def _wanted_grants(
    definition: _TenantDefinition, people: _People, resources: _Resources
) -> tuple[_GrantKey, ...]:
    """Return the grants the definition names, with the sink's project and source IDs."""
    wanted: list[_GrantKey] = []
    for grant in definition.grants:
        project_id = None if grant.project_key is None else resources.project_ids[grant.project_key]
        source_id = None
        if grant.source_key is not None:
            source = resources.sources[grant.source_key]
            project_id, source_id = source.project_id, source.source_id
        target = ResourceRef(definition.tenant_id, project_id, source_id)
        wanted.append((people.group_ids[grant.group_name], target, grant.role))
    return tuple(wanted)


async def _add_named_grants(
    admin: AccessAdminService, actor: CallerAccess, wanted: Sequence[_GrantKey]
) -> int:
    """Create each named grant the tenant lacks, in order, the admin group's first.

    A group holds one grant per target, so a named grant held with another role is
    revoked and granted again with the named role. Returns how many were replaced.
    """
    held = await _every(
        partial(admin.list_grants, actor, group_id=None, limit=MAX_ADMIN_PAGE_LIMIT)
    )
    present = {_grant_key(grant) for grant in held}
    replaced = 0
    for group_id, target, role in wanted:
        if (group_id, target, role) in present:
            continue
        for grant in _held_on(held, group_id, target):
            await admin.revoke_grant(actor, grant_id=grant.grant_id)
            replaced += 1
        await admin.grant(actor, group_id=group_id, target=target, role=role)
    return replaced


def _held_on(held: Sequence[Grant], group_id: GroupId, target: ResourceRef) -> list[Grant]:
    """Return the held grants of ``group_id`` on ``target``, whatever their role."""
    return [grant for grant in held if (grant.group_id, grant.target) == (group_id, target)]


async def _revoke_unnamed_grants(
    admin: AccessAdminService, actor: CallerAccess, wanted: Sequence[_GrantKey]
) -> int:
    """Revoke every grant of the tenant that ``wanted`` lacks; return how many."""
    held = await _every(
        partial(admin.list_grants, actor, group_id=None, limit=MAX_ADMIN_PAGE_LIMIT)
    )
    unnamed = [grant for grant in held if _grant_key(grant) not in wanted]
    for grant in unnamed:
        await admin.revoke_grant(actor, grant_id=grant.grant_id)
    return len(unnamed)


def _grant_key(grant: Grant) -> _GrantKey:
    return grant.group_id, grant.target, grant.role


async def _remove_extra_sources(
    sink: CanarySourceSink, definition: _TenantDefinition, resources: _Resources
) -> int:
    """Remove each extra source the sink holds for the tenant; return how many."""
    extra_keys = {
        (resources.project_ids[source.project_key], source.key)
        for source in definition.extra_sources
    }
    held = await sink.sources(definition.tenant_id)
    extras = [source for source in held if (source.project_id, source.source_key) in extra_keys]
    for source in extras:
        await sink.remove_source(source, tenant_id=definition.tenant_id)
    return len(extras)


async def _revoke_other_keys(admin: AccessAdminService, actor: CallerAccess) -> int:
    """Revoke every unrevoked key of the tenant but the acting one; return how many."""
    keys = await _every(partial(admin.list_keys, actor, limit=MAX_ADMIN_PAGE_LIMIT))
    others = [key for key in keys if key.revoked_at is None and key.key_id != actor.key_id]
    for key in others:
        await admin.revoke_key(actor, key_id=key.key_id, reason=REVOCATION_REASON)
    return len(others)


async def _issue_corpus_keys(
    admin: AccessAdminService,
    actor: CallerAccess,
    definition: _TenantDefinition,
    people: _People,
    run_keys: list[ApiKeyId],
) -> dict[str, SecretStr]:
    """Issue one key per corpus key of the tenant; return raw keys by corpus key name.

    Each new key's ID is added to ``run_keys`` as soon as it exists.
    """
    issued: dict[str, SecretStr] = {}
    for key in definition.keys:
        new = await admin.issue_key(
            actor,
            owner=_owner(key, people, definition.tenant_id),
            name=_key_name(key.name),
            lifetime=_KEY_LIFETIME,
        )
        run_keys.append(new.key_id)
        issued[key.name] = SecretStr(new.raw_key)
    return issued


def _key_name(corpus_key_name: str) -> str:
    """Return the stored name of a corpus key's key, such as ``canary-hr-user``."""
    return "canary-" + corpus_key_name.replace(".", "-")


def _owner(key: CanaryKey, people: _People, tenant_id: TenantId) -> Caller:
    """Return the user or service group a corpus key acts for.

    A personal corpus key without an email raises ``ValueError``.
    """
    if key.kind is CallerKind.SERVICE:
        return Caller(CallerKind.SERVICE, people.group_ids[key.group_names[0]], tenant_id)
    if key.email is None:
        raise ValueError(f"personal canary key {key.name} has no email")
    return Caller(CallerKind.USER, people.user_ids[key.email], tenant_id)


async def _ingest(
    sink: CanarySourceSink, definition: _TenantDefinition, resources: _Resources
) -> None:
    """Ingest each corpus source's documents, one source after another."""
    for source in definition.sources:
        documents = [doc for doc in definition.documents if doc.source_key == source.key]
        await sink.ingest(resources.sources[source.key], documents, tenant_id=definition.tenant_id)


async def _snapshot(
    tools: CanaryResetTools, actor: CallerAccess, resources: _Resources
) -> CanarySnapshot:
    """Read the tenant's end state through the admin listings and the sink."""
    admin = tools.admin
    tenant = actor.caller.tenant_id
    users = await _every(partial(admin.list_users, actor, limit=MAX_ADMIN_PAGE_LIMIT))
    groups = await _every(partial(admin.list_groups, actor, limit=MAX_ADMIN_PAGE_LIMIT))
    grants = await _every(
        partial(admin.list_grants, actor, group_id=None, limit=MAX_ADMIN_PAGE_LIMIT)
    )
    keys = await _every(partial(admin.list_keys, actor, limit=MAX_ADMIN_PAGE_LIMIT))
    held = await tools.sink.sources(tenant)
    emails: dict[str, str] = {user.user_id: user.email for user in users}
    group_names: dict[str, str] = {group.group_id: group.name for group in groups}
    project_keys: dict[str, str] = {pid: key for key, pid in resources.project_ids.items()}
    source_keys: dict[str, str] = {source.source_id: source.source_key for source in held}
    memberships: set[tuple[str, str, str]] = set()
    for group in groups:
        listing = partial(
            admin.list_members, actor, group_id=group.group_id, limit=MAX_ADMIN_PAGE_LIMIT
        )
        memberships.update((tenant, group.name, member.email) for member in await _every(listing))
    return CanarySnapshot(
        users=frozenset(emails.values()),
        groups=frozenset((tenant, name) for name in group_names.values()),
        memberships=frozenset(memberships),
        grants=frozenset(
            (
                tenant,
                group_names.get(grant.group_id, grant.group_id),
                _named(project_keys, grant.target.project_id),
                _named(source_keys, grant.target.source_id),
                grant.role.value,
            )
            for grant in grants
        ),
        active_keys=frozenset(
            (tenant, _owner_label(key.owner, emails, group_names), key.name)
            for key in keys
            if key.revoked_at is None
        ),
        sources=frozenset(
            (tenant, project_keys.get(source.project_id, source.project_id), source.source_key)
            for source in held
        ),
    )


def _named(keys: Mapping[str, str], resource_id: str | None) -> str | None:
    """Return the key a project or source ID stands for, or the ID if it is unknown."""
    if resource_id is None:
        return None
    return keys.get(resource_id, resource_id)


def _owner_label(owner: Caller, emails: Mapping[str, str], groups: Mapping[str, str]) -> str:
    """Return ``user:<email>`` or ``group:<name>`` for a key owner of the tenant."""
    if owner.kind is CallerKind.SERVICE:
        return f"group:{groups.get(owner.id, owner.id)}"
    return f"user:{emails.get(owner.id, owner.id)}"


def _union(parts: Sequence[CanarySnapshot]) -> CanarySnapshot:
    """Join the snapshots of several tenants into one."""
    return CanarySnapshot(
        users=frozenset(row for part in parts for row in part.users),
        groups=frozenset(row for part in parts for row in part.groups),
        memberships=frozenset(row for part in parts for row in part.memberships),
        grants=frozenset(row for part in parts for row in part.grants),
        active_keys=frozenset(row for part in parts for row in part.active_keys),
        sources=frozenset(row for part in parts for row in part.sources),
    )


async def _every[T](fetch: _PageFetch[T]) -> list[T]:
    """Read every page of an admin listing, in order."""
    items: list[T] = []
    cursor: str | None = None
    while True:
        page = await fetch(cursor=cursor)
        items.extend(page.items)
        if page.next_cursor is None:
            return items
        cursor = page.next_cursor
