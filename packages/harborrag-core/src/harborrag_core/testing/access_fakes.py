"""In-memory PermissionReader built from the canary corpus.

The store is the engine's only test double for permission data. Results are immutable
values, so tests change state only through the public controls.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Self

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ports.access import LoadedKey, PermissionReader
from harborrag_core.schemas.ids import (
    ApiKeyId,
    DocumentId,
    GrantId,
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
    UserId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.security.access_rules import DocumentFacts, LocatedResources, Narrowing
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.grants import Caller, CallerKind, Grant, ResourceRef
from harborrag_core.testing.acl_canary import (
    CanaryCorpus,
    canary_document_id,
    canary_project_id,
    canary_source_id,
    canary_version_id,
    grant_target,
)

KEY_LIFETIME = timedelta(days=90)


def descending_grant_ids(count: int) -> list[GrantId]:
    """Return ``count`` new grant IDs, highest first, to assign in corpus order."""
    return sorted((new_grant_id() for _ in range(count)), reverse=True)


@dataclass(frozen=True)
class _StoredKey:
    key_id: ApiKeyId
    secret_hash: str
    environment: str
    caller: Caller
    expires_at: datetime
    revoked_at: datetime | None


class InMemoryAccessStore(PermissionReader):
    """Permission store held in memory, with controls for failure and revocation tests.

    Build it with ``from_corpus``. Project IDs are the project keys, and source, document
    and version IDs follow the ``canary_*_id`` helpers. Users and groups get random IDs,
    found by name through ``user_id`` and ``group_id``. Grant IDs are random too, but
    descend in corpus order, so a reader that returns grants in corpus order instead of
    by grant ID is caught.

    Attributes:
        fail: When true, every method that reads the store counts the call and raises
            ``HarborAuthorizationUnavailableError``.
        calls: Number of calls per method name.
    """

    fail: bool
    calls: Counter[str]

    def __init__(self) -> None:
        self.fail = False
        self.calls = Counter()
        self._users: dict[str, UserId] = {}
        self._groups: dict[str, GroupId] = {}
        self._group_tenants: dict[GroupId, TenantId] = {}
        self._memberships: dict[UserId, frozenset[GroupId]] = {}
        self._grants: list[Grant] = []
        self._keys: dict[ApiKeyId, _StoredKey] = {}
        self._key_ids: dict[str, ApiKeyId] = {}
        self._tenants: set[TenantId] = set()
        self._projects: dict[ProjectId, TenantId] = {}
        self._sources: dict[SourceId, ResourceRef] = {}
        self._documents: dict[DocumentId, DocumentFacts] = {}
        self._documents_by_name: dict[tuple[str, str], DocumentFacts] = {}
        self._deleted_owners: set[str] = set()

    @classmethod
    def from_corpus(
        cls,
        corpus: CanaryCorpus,
        *,
        environment: str = "dev",
        issued_at: datetime | None = None,
    ) -> tuple[Self, Mapping[str, str]]:
        """Build a store from the corpus.

        Args:
            corpus: Tenants, groups, grants, keys and documents to load.
            environment: Environment of the generated keys: ``dev``, ``staging`` or ``prod``.
            issued_at: When the keys were issued, or ``None`` for now; each expires 90 days later.

        Returns:
            The store and the raw key of each key name.
        """
        store = cls()
        store._load_resources(corpus)
        store._load_groups(corpus)
        raw_keys = store._load_keys(
            corpus, environment, utc_now() if issued_at is None else issued_at
        )
        return store, raw_keys

    def user_id(self, name: str) -> UserId:
        """Return the ID of the user who owns the personal key ``name``."""
        return self._users[name]

    def group_id(self, name: str) -> GroupId:
        """Return the ID of the group ``name``."""
        return self._groups[name]

    def key_id(self, name: str) -> ApiKeyId:
        """Return the ID of the key ``name``."""
        return self._key_ids[name]

    def document(self, source_key: str, document_name: str) -> DocumentFacts:
        """Return the facts of a document by its source key and file name."""
        return self._documents_by_name[(source_key, document_name)]

    def revoke_grant(self, group_name: str, source_key: str) -> None:
        """Remove the grants a group holds on one source.

        Args:
            group_name: Name of the group.
            source_key: Key of the source the grants name.

        Raises:
            KeyError: The group holds no grant on that source.
        """
        group_id = self._groups[group_name]
        source_id = canary_source_id(source_key)
        kept = [
            grant
            for grant in self._grants
            if not (grant.group_id == group_id and grant.target.source_id == source_id)
        ]
        if len(kept) == len(self._grants):
            raise KeyError((group_name, source_key))
        self._grants = kept

    def revoke_key(self, name: str, at: datetime) -> None:
        """Mark the key ``name`` revoked at ``at``."""
        self._replace_key(name, revoked_at=at)

    def set_key_expiry(self, name: str, at: datetime) -> None:
        """Make the key ``name`` expire at ``at``."""
        self._replace_key(name, expires_at=at)

    def delete_owner(self, name: str) -> None:
        """Delete the user or service group that owns the key ``name``; the key row stays."""
        self._deleted_owners.add(self._keys[self._key_ids[name]].caller.id)

    async def load_key(self, key_id: ApiKeyId) -> LoadedKey | None:
        """Load a key with its owner's groups and grants.

        Returns ``None`` for an unknown key and for a key whose owner was deleted.
        """
        self._enter("load_key")
        stored = self._keys.get(key_id)
        if stored is None or stored.caller.id in self._deleted_owners:
            return None
        group_ids, grants = self._grants_of(stored.caller)
        return LoadedKey(
            key_id=stored.key_id,
            secret_hash=stored.secret_hash,
            environment=stored.environment,
            caller=stored.caller,
            expires_at=stored.expires_at,
            revoked_at=stored.revoked_at,
            group_ids=group_ids,
            grants=grants,
        )

    async def caller_grants(self, caller: Caller) -> tuple[frozenset[GroupId], tuple[Grant, ...]]:
        """Return the caller's groups and their grants."""
        self._enter("caller_grants")
        return self._grants_of(caller)

    async def locate(self, tenant_id: TenantId, narrowing: Narrowing) -> LocatedResources:
        """Return the named projects and sources that exist, whatever their tenant."""
        self._enter("locate")
        return LocatedResources(
            projects=MappingProxyType(
                {
                    project_id: self._projects[project_id]
                    for project_id in narrowing.project_ids
                    if project_id in self._projects
                }
            ),
            sources=MappingProxyType(
                {
                    source_id: self._sources[source_id]
                    for source_id in narrowing.source_ids
                    if source_id in self._sources
                }
            ),
            tenant_exists=tenant_id in self._tenants,
        )

    async def document_facts(
        self, document_ids: Collection[DocumentId]
    ) -> Mapping[DocumentId, DocumentFacts]:
        """Return the facts of the documents that exist; no IDs never reach the store."""
        if not document_ids:
            return MappingProxyType({})
        self._enter("document_facts")
        return MappingProxyType(
            {
                document_id: self._documents[document_id]
                for document_id in document_ids
                if document_id in self._documents
            }
        )

    def _enter(self, method: str) -> None:
        self.calls[method] += 1
        if self.fail:
            raise HarborAuthorizationUnavailableError("permission store unavailable")

    def _grants_of(self, caller: Caller) -> tuple[frozenset[GroupId], tuple[Grant, ...]]:
        """Return the caller's groups in its own tenant and their grants by grant ID."""
        if caller.kind is CallerKind.SERVICE:
            if caller.id in self._deleted_owners or caller.id not in self._groups.values():
                return frozenset(), ()
            candidates = frozenset({GroupId(caller.id)})
        else:
            candidates = self._memberships.get(UserId(caller.id), frozenset())
        group_ids = frozenset(
            group_id for group_id in candidates if self._group_tenants[group_id] == caller.tenant_id
        )
        grants = sorted(
            (grant for grant in self._grants if grant.group_id in group_ids),
            key=lambda grant: grant.grant_id,
        )
        return group_ids, tuple(grants)

    def _replace_key(
        self, name: str, *, expires_at: datetime | None = None, revoked_at: datetime | None = None
    ) -> None:
        key_id = self._key_ids[name]
        stored = self._keys[key_id]
        self._keys[key_id] = replace(
            stored,
            expires_at=stored.expires_at if expires_at is None else expires_at,
            revoked_at=stored.revoked_at if revoked_at is None else revoked_at,
        )

    def _load_resources(self, corpus: CanaryCorpus) -> None:
        self._tenants.update(TenantId(tenant.tenant_id) for tenant in corpus.tenants)
        for project in corpus.projects:
            self._tenants.add(TenantId(project.tenant_id))
            self._projects[canary_project_id(project.key)] = TenantId(project.tenant_id)
        for source in corpus.sources:
            project = corpus.project(source.project_key)
            self._sources[canary_source_id(source.key)] = ResourceRef(
                TenantId(project.tenant_id),
                canary_project_id(project.key),
                canary_source_id(source.key),
            )
        for document in corpus.documents:
            source = corpus.source(document.source_key)
            project = corpus.project(source.project_key)
            facts = DocumentFacts(
                canary_document_id(document),
                SourceLabels(
                    project.tenant_id,
                    str(canary_project_id(project.key)),
                    str(canary_source_id(source.key)),
                ),
                canary_version_id(document, document.superseded_versions + 1),
            )
            self._documents[facts.document_id] = facts
            self._documents_by_name[(document.source_key, document.name)] = facts

    def _load_groups(self, corpus: CanaryCorpus) -> None:
        for group in corpus.groups:
            group_id = new_group_id()
            self._groups[group.name] = group_id
            self._group_tenants[group_id] = TenantId(group.tenant_id)
        for grant_id, grant in zip(
            descending_grant_ids(len(corpus.grants)), corpus.grants, strict=True
        ):
            self._grants.append(
                Grant(
                    grant_id,
                    self._groups[grant.group_name],
                    grant_target(corpus, grant),
                    grant.role,
                )
            )

    def _load_keys(
        self, corpus: CanaryCorpus, environment: str, issued_at: datetime
    ) -> dict[str, str]:
        raw_keys: dict[str, str] = {}
        for key in corpus.keys:
            tenant_id = TenantId(key.tenant_id)
            group_ids = frozenset(self._groups[name] for name in key.group_names)
            if key.kind is CallerKind.SERVICE:
                caller = Caller(CallerKind.SERVICE, self._groups[key.group_names[0]], tenant_id)
            else:
                user_id = new_user_id()
                self._users[key.name] = user_id
                self._memberships[user_id] = group_ids
                caller = Caller(CallerKind.USER, user_id, tenant_id)
            new_key = generate_key(environment)
            key_id = ApiKeyId(new_key.key_id)
            self._keys[key_id] = _StoredKey(
                key_id,
                new_key.secret_hash,
                environment,
                caller,
                issued_at + KEY_LIFETIME,
                None,
            )
            self._key_ids[key.name] = key_id
            raw_keys[key.name] = new_key.raw_key
        return raw_keys
