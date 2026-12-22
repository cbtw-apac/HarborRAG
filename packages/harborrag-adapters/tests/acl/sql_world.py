"""The canary corpus seeded into a migrated control-plane database, read by the SQL reader.

Seeding and every control write through the owner's engine. The reader runs on its own
engine, whose statements are counted, so a test sees exactly what one lookup costs.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Self

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from harborrag_adapters.repositories.database.control_plane.engine import create_access_engine
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
)
from harborrag_adapters.repositories.database.control_plane.schemas import (
    ProjectRow,
    SourceRow,
    TenantRow,
)
from harborrag_adapters.repositories.database.control_plane.schemas_access import (
    AclApiKeyRow,
    AclGrantRow,
    AclGroupMembershipRow,
    AclGroupRow,
    AclUserRow,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    DOCUMENT_VERSIONS,
    DOCUMENTS,
)
from harborrag_core.ingestion import DocumentVersionState
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.ids import (
    ApiKeyId,
    DocumentId,
    GroupId,
    ProjectId,
    TenantId,
    UserId,
    new_grant_id,
    new_group_id,
    new_user_id,
)
from harborrag_core.security.access_rules import DocumentFacts
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import (
    TENANT_A,
    CanaryCorpus,
    CanaryDocument,
    CanaryKey,
    canary_document_id,
    canary_project_id,
    canary_source_id,
    canary_version_id,
    grant_target,
)
from harborrag_core.security.grants import CallerKind, GrantRole
from harborrag_core.testing.access_fakes import KEY_LIFETIME, descending_grant_ids

SEED_ACTOR = "acl-canary-seed"
CONNECTOR_TYPE = "localfile"
WORLD_LOOKUP_TIMEOUT = timedelta(seconds=5)
BROKEN_STORE_DSN = "postgresql+asyncpg://acl:unused@127.0.0.1:1/acl"
"""A store nobody listens on: every lookup on it is refused."""


@dataclass
class _SeededIds:
    """IDs the seeder generated, found again by name.

    Attributes:
        users: User ID of each personal key's owner, by key name.
        groups: Group ID by group name.
        key_ids: Key ID by key name.
        raw_keys: Raw key by key name, shown once like a real issue.
        documents: Facts of each document by source key and file name.
    """

    users: dict[str, UserId] = field(default_factory=dict)
    groups: dict[str, GroupId] = field(default_factory=dict)
    key_ids: dict[str, ApiKeyId] = field(default_factory=dict)
    raw_keys: dict[str, str] = field(default_factory=dict)
    documents: dict[tuple[str, str], DocumentFacts] = field(default_factory=dict)


class SqlCanaryWorld:
    """The canary corpus in a migrated database, behind a ``SqlPermissionReader``.

    Build it with ``seed``, then ``open_reader``. Project IDs are the project keys, and
    source, document and version IDs follow the ``canary_*_id`` helpers, as in the
    in-memory store. Grant IDs descend in corpus order, which is also insertion order.

    Args:
        owner: Engine with write access, used for seeding and every control.
        seeded: IDs the seeder generated.
        issued_at: When the seeded rows were created; later rows reuse it.
    """

    def __init__(self, owner: AsyncEngine, seeded: _SeededIds, issued_at: datetime) -> None:
        self._owner = owner
        self._seeded = seeded
        self._issued_at = issued_at
        self._reader_engine: AsyncEngine | None = None
        self._reader: SqlPermissionReader | None = None
        self._statements = 0

    @classmethod
    async def seed(
        cls,
        owner_engine: AsyncEngine,
        corpus: CanaryCorpus,
        *,
        environment: str,
        issued_at: datetime,
    ) -> Self:
        """Insert the corpus and return the world, without a reader yet.

        Each canary document's last version is ACTIVE and named by
        ``documents.active_document_version_id``; earlier ones are RETIRED. Keys come
        from ``generate_key`` and expire 90 days after ``issued_at``.

        Args:
            owner_engine: Engine with write access to a database migrated to head.
            corpus: Tenants, groups, grants, keys and documents to insert.
            environment: Environment of the generated keys.
            issued_at: When the keys and rows were created; timezone-aware.

        Returns:
            The seeded world.
        """
        seeded = _SeededIds()
        async with owner_engine.begin() as connection:
            await _insert_resources(connection, corpus, issued_at, seeded)
            await _insert_groups(connection, corpus, issued_at, seeded)
            await _insert_keys(connection, corpus, environment, issued_at, seeded)
        return cls(owner_engine, seeded, issued_at)

    @classmethod
    async def seed_resources(
        cls, owner_engine: AsyncEngine, corpus: CanaryCorpus, *, issued_at: datetime
    ) -> Self:
        """Insert only the corpus's tenants, projects, sources and documents.

        No users, groups, grants or keys: the state before a tenant bootstrap.

        Args:
            owner_engine: Engine with write access to a database migrated to head.
            corpus: Tenants, projects, sources and documents to insert.
            issued_at: When the rows were created; timezone-aware.

        Returns:
            The seeded world, without a reader yet.
        """
        seeded = _SeededIds()
        async with owner_engine.begin() as connection:
            await _insert_resources(connection, corpus, issued_at, seeded)
        return cls(owner_engine, seeded, issued_at)

    def open_reader(self, dsn: str) -> None:
        """Point the reader at ``dsn`` and count every statement its engine runs."""
        engine = create_access_engine(dsn, lookup_timeout=WORLD_LOOKUP_TIMEOUT)
        sa.event.listen(engine.sync_engine, "before_cursor_execute", self._count_statement)
        self._reader_engine = engine
        self._reader = SqlPermissionReader(engine, timeout=WORLD_LOOKUP_TIMEOUT)

    async def close(self) -> None:
        """Dispose of the reader's engine; the owner's engine belongs to the caller."""
        if self._reader_engine is not None:
            await self._reader_engine.dispose()

    @property
    def reader(self) -> SqlPermissionReader:
        """The reader under test."""
        if self._reader is None:
            raise RuntimeError("open_reader was not called")
        return self._reader

    @property
    def raw_keys(self) -> Mapping[str, str]:
        """The raw key of each key name."""
        return self._seeded.raw_keys

    def user_id(self, name: str) -> UserId:
        """Return the ID of the user who owns the personal key ``name``."""
        return self._seeded.users[name]

    def group_id(self, name: str) -> GroupId:
        """Return the ID of the group ``name``."""
        return self._seeded.groups[name]

    def key_id(self, name: str) -> ApiKeyId:
        """Return the ID of the key ``name``."""
        return self._seeded.key_ids[name]

    def document(self, source_key: str, name: str) -> DocumentFacts:
        """Return the facts of a document by its source key and file name."""
        return self._seeded.documents[(source_key, name)]

    async def revoke_key(self, name: str, at: datetime) -> None:
        """Mark the key ``name`` revoked at ``at``."""
        await self._update_key(name, revoked_at=at)

    async def set_key_expiry(self, name: str, at: datetime) -> None:
        """Make the key ``name`` expire at ``at``."""
        await self._update_key(name, expires_at=at)

    async def set_legacy_owner(self, name: str, owner: str) -> None:
        """Give the key ``name`` an old owner, as migration 0055 does for a moved key."""
        await self._update_key(name, legacy_owner=owner)

    async def revoke_grant(self, group_name: str, source_key: str) -> None:
        """Delete the grants a group holds on one source.

        Args:
            group_name: Name of the group.
            source_key: Key of the source the grants name.

        Raises:
            KeyError: The group holds no grant on that source.
        """
        statement = sa.delete(AclGrantRow).where(
            AclGrantRow.group_id == self._seeded.groups[group_name],
            AclGrantRow.source_id == canary_source_id(source_key),
        )
        async with self._owner.begin() as connection:
            deleted = (await connection.execute(statement)).rowcount
        if not deleted:
            raise KeyError((group_name, source_key))

    async def add_unlabelled_document(self, document_id: DocumentId) -> None:
        """Insert a TENANT_A document with no project and no source, as before migration 0054."""
        async with self._owner.begin() as connection:
            await connection.execute(
                sa.insert(DOCUMENTS), [_document_row(document_id, TENANT_A, self._issued_at)]
            )

    async def add_tenant_row(self, tenant_id: TenantId) -> None:
        """Insert a ``tenants`` row with no project, as a bootstrap leaves a new tenant."""
        async with self._owner.begin() as connection:
            await connection.execute(
                sa.insert(TenantRow).values(tenant_id=tenant_id, created_at=self._issued_at)
            )

    async def add_project(self, tenant_id: TenantId, project_id: ProjectId) -> None:
        """Insert a project of ``tenant_id`` without adding a ``tenants`` row for it."""
        async with self._owner.begin() as connection:
            await connection.execute(
                sa.insert(ProjectRow).values(
                    id=project_id,
                    tenant_id=tenant_id,
                    name=project_id,
                    collection=f"collection_{project_id}",
                    created_at=self._issued_at,
                    updated_at=self._issued_at,
                )
            )

    async def grant_every_tenant(self, group_name: str) -> None:
        """Insert a reader grant over every tenant for ``group_name``, in its own tenant."""
        group_id = self._seeded.groups[group_name]
        async with self._owner.begin() as connection:
            tenant_id = await connection.scalar(
                sa.select(AclGroupRow.tenant_id).where(AclGroupRow.group_id == group_id)
            )
            await connection.execute(
                sa.insert(AclGrantRow).values(
                    grant_id=new_grant_id(),
                    group_id=group_id,
                    tenant_id=tenant_id,
                    project_id=None,
                    source_id=None,
                    all_tenants=True,
                    role=GrantRole.READER.value,
                    created_at=self._issued_at,
                    created_by=SEED_ACTOR,
                )
            )

    def round_trips(self) -> int:
        """Return how many statements the reader's engines ran since the world was built."""
        return self._statements

    async def break_store(self) -> None:
        """Point the reader at a store that refuses every connection."""
        await self.close()
        self.open_reader(BROKEN_STORE_DSN)

    async def _update_key(self, name: str, **values: datetime | str) -> None:
        statement = (
            sa.update(AclApiKeyRow)
            .where(AclApiKeyRow.key_id == self._seeded.key_ids[name])
            .values(**values)
        )
        async with self._owner.begin() as connection:
            await connection.execute(statement)

    def _count_statement(self, *event_args: object) -> None:
        del event_args
        self._statements += 1


async def _insert_resources(
    connection: AsyncConnection, corpus: CanaryCorpus, issued_at: datetime, seeded: _SeededIds
) -> None:
    """Insert tenants, projects, sources, documents and their versions."""
    await connection.execute(
        sa.insert(TenantRow),
        [{"tenant_id": tenant.tenant_id, "created_at": issued_at} for tenant in corpus.tenants],
    )
    await connection.execute(
        sa.insert(ProjectRow),
        [
            {
                "id": canary_project_id(project.key),
                "tenant_id": project.tenant_id,
                "name": project.display_name,
                "collection": f"collection_{project.key}",
                "created_at": issued_at,
                "updated_at": issued_at,
            }
            for project in corpus.projects
        ],
    )
    await connection.execute(
        sa.insert(SourceRow),
        [
            {
                "id": canary_source_id(source.key),
                "tenant_id": corpus.project(source.project_key).tenant_id,
                "project_id": canary_project_id(source.project_key),
                "connection_id": source.key,
                "source_key": source.key,
                "source_type": CONNECTOR_TYPE,
                "name": source.key,
                "created_by": SEED_ACTOR,
                "updated_by": SEED_ACTOR,
                "created_at": issued_at,
                "updated_at": issued_at,
            }
            for source in corpus.sources
        ],
    )
    documents: list[dict[str, Any]] = []
    versions: list[dict[str, Any]] = []
    for document in corpus.documents:
        facts = _facts_of(corpus, document)
        seeded.documents[(document.source_key, document.name)] = facts
        documents.append(
            _document_row(
                facts.document_id,
                facts.labels.tenant_id,
                issued_at,
                labels=facts.labels,
                active_version_id=facts.active_version_id,
            )
        )
        versions.extend(_version_rows(document, issued_at))
    await connection.execute(sa.insert(DOCUMENTS), documents)
    await connection.execute(sa.insert(DOCUMENT_VERSIONS), versions)


def _facts_of(corpus: CanaryCorpus, document: CanaryDocument) -> DocumentFacts:
    """Return the labels and ACTIVE version a canary document is seeded with."""
    source = corpus.source(document.source_key)
    project = corpus.project(source.project_key)
    return DocumentFacts(
        canary_document_id(document),
        SourceLabels(
            project.tenant_id,
            str(canary_project_id(project.key)),
            str(canary_source_id(source.key)),
        ),
        canary_version_id(document, document.superseded_versions + 1),
    )


def _document_row(
    document_id: str,
    tenant_id: str,
    created_at: datetime,
    *,
    labels: SourceLabels | None = None,
    active_version_id: str | None = None,
) -> dict[str, Any]:
    """Return one ``documents`` row, unlabelled when ``labels`` is ``None``."""
    connection_id = "unlabelled" if labels is None else labels.source_id
    return {
        "document_id": document_id,
        "tenant_id": tenant_id,
        "source_scope_id": f"scope_{connection_id}",
        "connector_type": CONNECTOR_TYPE,
        "connection_id": connection_id,
        "source_item_id": document_id,
        "active_document_version_id": active_version_id,
        "created_at": created_at,
        "updated_at": created_at,
        "project_id": None if labels is None else labels.project_id,
        "source_id": None if labels is None else labels.source_id,
    }


def _version_rows(document: CanaryDocument, issued_at: datetime) -> list[dict[str, Any]]:
    """Return a document's versions: RETIRED ones first, the ACTIVE one last."""
    active = document.superseded_versions + 1
    return [
        {
            "document_version_id": canary_version_id(document, number),
            "source_scope_id": f"scope_{canary_source_id(document.source_key)}",
            "document_id": canary_document_id(document),
            "canonical_content_hash": f"{number:064x}",
            "retrieval_metadata_hash": f"{number:064x}",
            "processing_fingerprint": SEED_ACTOR,
            "admission_change_key": SEED_ACTOR,
            "status": (
                DocumentVersionState.ACTIVE if number == active else DocumentVersionState.RETIRED
            ).value,
            "created_at": issued_at,
            "updated_at": issued_at,
            "activated_at": issued_at,
            "retired_at": None if number == active else issued_at,
        }
        for number in range(1, active + 1)
    ]


async def _insert_groups(
    connection: AsyncConnection, corpus: CanaryCorpus, issued_at: datetime, seeded: _SeededIds
) -> None:
    """Insert the groups and their grants."""
    for group in corpus.groups:
        seeded.groups[group.name] = new_group_id()
    await connection.execute(
        sa.insert(AclGroupRow),
        [
            {
                "group_id": seeded.groups[group.name],
                "tenant_id": group.tenant_id,
                "name": group.name,
                "created_at": issued_at,
                "created_by": SEED_ACTOR,
            }
            for group in corpus.groups
        ],
    )
    grants = []
    for grant_id, grant in zip(
        descending_grant_ids(len(corpus.grants)), corpus.grants, strict=True
    ):
        target = grant_target(corpus, grant)
        grants.append(
            {
                "grant_id": grant_id,
                "group_id": seeded.groups[grant.group_name],
                "tenant_id": target.tenant_id,
                "project_id": target.project_id,
                "source_id": target.source_id,
                "all_tenants": target.all_tenants,
                "role": grant.role.value,
                "created_at": issued_at,
                "created_by": SEED_ACTOR,
            }
        )
    await connection.execute(sa.insert(AclGrantRow), grants)


async def _insert_keys(
    connection: AsyncConnection,
    corpus: CanaryCorpus,
    environment: str,
    issued_at: datetime,
    seeded: _SeededIds,
) -> None:
    """Insert the owners of the personal keys, their memberships and every key."""
    for key in corpus.keys:
        new_key = generate_key(environment)
        seeded.key_ids[key.name] = ApiKeyId(new_key.key_id)
        seeded.raw_keys[key.name] = new_key.raw_key
        owner: dict[str, str | None] = {"user_id": None, "group_id": None}
        if key.kind is CallerKind.SERVICE:
            owner["group_id"] = seeded.groups[key.group_names[0]]
        else:
            owner["user_id"] = await _insert_user(connection, key, issued_at, seeded)
        await connection.execute(
            sa.insert(AclApiKeyRow).values(
                key_id=new_key.key_id,
                tenant_id=key.tenant_id,
                name=key.name,
                secret_hash=new_key.secret_hash,
                environment=environment,
                created_at=issued_at,
                created_by=SEED_ACTOR,
                expires_at=issued_at + KEY_LIFETIME,
                **owner,
            )
        )


async def _insert_user(
    connection: AsyncConnection, key: CanaryKey, issued_at: datetime, seeded: _SeededIds
) -> UserId:
    """Insert the person behind a personal key and their memberships; return their ID."""
    user_id = new_user_id()
    seeded.users[key.name] = user_id
    await connection.execute(
        sa.insert(AclUserRow).values(
            user_id=user_id,
            tenant_id=key.tenant_id,
            email=key.email,
            display_name=key.name,
            created_at=issued_at,
            created_by=SEED_ACTOR,
        )
    )
    for group_name in key.group_names:
        await connection.execute(
            sa.insert(AclGroupMembershipRow).values(
                group_id=seeded.groups[group_name],
                user_id=user_id,
                tenant_id=key.tenant_id,
                created_at=issued_at,
                created_by=SEED_ACTOR,
            )
        )
    return user_id
