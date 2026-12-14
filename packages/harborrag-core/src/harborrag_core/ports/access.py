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

from harborrag_core.schemas.ids import ApiKeyId, DocumentId, GroupId, TenantId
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
    """

    key_id: ApiKeyId
    secret_hash: str = field(repr=False)
    environment: str
    caller: Caller
    expires_at: datetime
    revoked_at: datetime | None
    group_ids: frozenset[GroupId]
    grants: tuple[Grant, ...]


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

        Read fresh, without any cache, for the admin ``explain`` operation and the HTTP
        ``/v1/me`` endpoint. Only groups of ``caller.tenant_id`` count, so a caller named
        with another tenant has no groups and no grants. So does a service caller whose
        group no longer exists.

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
