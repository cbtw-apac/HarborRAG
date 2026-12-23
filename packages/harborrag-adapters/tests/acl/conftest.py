"""Database fixtures for the SQL-backed access-control tests.

``permission_world`` puts the canary corpus behind each ``PermissionReader``: the
in-memory store (``unit``), the SQL reader on SQLite (``contract``) and the SQL reader on
PostgreSQL through the search login (``integration``). A SQL-only module parametrizes
``world_backend`` with ``SQL_WORLD_BACKENDS``. ``admin_world`` does the same for the
``AccessAdminStore``: the in-memory store, and ``SqlAccessAdminStore`` on the owner's
engine of each SQL world. The disposable PostgreSQL, Qdrant and FalkorDB fixtures, such as
``acl_postgres_url`` and ``search_login_url``, and the migrated ``acl_sqlite_template``
come from the root ``conftest.py``.
"""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_core.ports.access import AccessAdminStore, PermissionReader
from harborrag_core.schemas.ids import (
    ApiKeyId,
    DocumentId,
    GroupId,
    ProjectId,
    TenantId,
    UserId,
    new_grant_id,
)
from harborrag_core.security.access_rules import DocumentFacts
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    CanaryCorpus,
)
from harborrag_core.security.grants import Grant, GrantRole, ResourceRef
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_runtime.testing.acl_postgres import database_from_template, enable_login

from .sql_admin_world import SqlAdminWorld
from .sql_world import SqlCanaryWorld

EMPTY_TEMPLATE = "template1"
"""The database ``CREATE DATABASE`` copies when it names no template: an empty one."""

LoginUrl = Callable[[str], Awaitable[sa.URL]]
"""Give a role LOGIN and a fresh password, and return its URL on the test database."""

SQLITE_WORLD = pytest.param("sqlite", marks=pytest.mark.contract)
POSTGRES_WORLD = pytest.param(
    "postgres", marks=[pytest.mark.integration, pytest.mark.xdist_group("acl_postgres")]
)
SQL_WORLD_BACKENDS = [SQLITE_WORLD, POSTGRES_WORLD]
"""The SQL reader on SQLite and on PostgreSQL, for ``indirect`` parametrization."""
SQLITE_SCHEMA = pytest.param("sqlite", marks=pytest.mark.unit)
POSTGRES_SCHEMA = pytest.param(
    "postgres", marks=[pytest.mark.integration, pytest.mark.xdist_group("acl_postgres")]
)
SCHEMA_BACKENDS = [SQLITE_SCHEMA, POSTGRES_SCHEMA]
"""SQLite and PostgreSQL for a schema test whose SQLite run is ``unit``."""
BACKFILL_REVISION = "0054"
BACKFILL_BATCH_SIZE = 5
"""Documents per page that ``small_batches`` makes migration 0054 walk."""
WORLD_BACKENDS = [pytest.param("in_memory", marks=pytest.mark.unit), *SQL_WORLD_BACKENDS]
"""Every ``PermissionReader`` and ``AccessAdminStore`` the contract suites run against."""

_SqlSeeder = Callable[[AsyncEngine], Awaitable[SqlCanaryWorld]]
"""Seed a migrated database through the owner's engine and return the world."""


class PermissionWorld(Protocol):
    """The canary corpus behind one ``PermissionReader``, with controls that change it.

    Keys are issued at ``CANARY_ISSUED_AT`` in ``dev`` and expire 90 days later.
    """

    @property
    def reader(self) -> PermissionReader:
        """The reader under test; read it again after ``break_store``."""
        ...

    @property
    def raw_keys(self) -> Mapping[str, str]:
        """The raw key of each key name."""
        ...

    def user_id(self, name: str) -> UserId:
        """Return the ID of the user who owns the personal key ``name``."""
        ...

    def group_id(self, name: str) -> GroupId:
        """Return the ID of the group ``name``."""
        ...

    def key_id(self, name: str) -> ApiKeyId:
        """Return the ID of the key ``name``."""
        ...

    def document(self, source_key: str, name: str) -> DocumentFacts:
        """Return the facts of a document by its source key and file name."""
        ...

    async def revoke_key(self, name: str, at: datetime) -> None:
        """Mark the key ``name`` revoked at ``at``."""
        ...

    async def set_key_expiry(self, name: str, at: datetime) -> None:
        """Make the key ``name`` expire at ``at``."""
        ...

    async def set_legacy_owner(self, name: str, owner: str) -> None:
        """Give the key ``name`` an old owner, as migration 0055 does for a moved key."""
        ...

    async def revoke_grant(self, group_name: str, source_key: str) -> None:
        """Remove the grants a group holds on one source; ``KeyError`` when it holds none."""
        ...

    async def add_unlabelled_document(self, document_id: DocumentId) -> None:
        """Store a document with no project and no source, where the store can hold one."""
        ...

    async def add_tenant_row(self, tenant_id: TenantId) -> None:
        """Store a tenant with a ``tenants`` row and no project, as a bootstrap leaves it."""
        ...

    async def add_project(self, tenant_id: TenantId, project_id: ProjectId) -> None:
        """Store a project of ``tenant_id`` without a ``tenants`` row for the tenant."""
        ...

    async def grant_every_tenant(self, group_name: str) -> None:
        """Give the group ``group_name`` a reader grant over every tenant, past the admin checks."""
        ...

    def round_trips(self) -> int:
        """Return how many store round trips the reader made since the world was built."""
        ...

    async def break_store(self) -> None:
        """Make every later lookup fail as an unreachable store."""
        ...


class InMemoryWorld:
    """``PermissionWorld`` over ``InMemoryAccessStore``; a round trip is one method call.

    Args:
        corpus: The corpus to load, with keys issued at ``CANARY_ISSUED_AT``.
    """

    def __init__(self, corpus: CanaryCorpus) -> None:
        self._corpus = corpus
        self._store, self._raw_keys = InMemoryAccessStore.from_corpus(
            corpus, issued_at=CANARY_ISSUED_AT
        )

    @property
    def reader(self) -> PermissionReader:
        """The in-memory store."""
        return self._store

    @property
    def raw_keys(self) -> Mapping[str, str]:
        """The raw key of each key name."""
        return self._raw_keys

    def user_id(self, name: str) -> UserId:
        """Return the ID of the user who owns the personal key ``name``."""
        return self._store.user_id(name)

    def group_id(self, name: str) -> GroupId:
        """Return the ID of the group ``name``."""
        return self._store.group_id(name)

    def key_id(self, name: str) -> ApiKeyId:
        """Return the ID of the key ``name``."""
        return self._store.key_id(name)

    def document(self, source_key: str, name: str) -> DocumentFacts:
        """Return the facts of a document by its source key and file name."""
        return self._store.document(source_key, name)

    async def revoke_key(self, name: str, at: datetime) -> None:
        """Mark the key ``name`` revoked at ``at``."""
        self._store.revoke_key(name, at)

    async def set_key_expiry(self, name: str, at: datetime) -> None:
        """Make the key ``name`` expire at ``at``."""
        self._store.set_key_expiry(name, at)

    async def set_legacy_owner(self, name: str, owner: str) -> None:
        """Give the key ``name`` an old owner."""
        self._store.set_legacy_owner(name, owner)

    async def revoke_grant(self, group_name: str, source_key: str) -> None:
        """Remove the grants a group holds on one source."""
        self._store.revoke_grant(group_name, source_key)

    async def add_unlabelled_document(self, document_id: DocumentId) -> None:
        """Do nothing: the store holds only labelled documents and leaves out the rest."""
        del document_id

    async def add_tenant_row(self, tenant_id: TenantId) -> None:
        """Add a tenant with no project."""
        self._store.add_tenant_row(tenant_id)

    async def add_project(self, tenant_id: TenantId, project_id: ProjectId) -> None:
        """Add a project without a ``tenants`` row for its tenant."""
        self._store.add_project(tenant_id, project_id)

    async def grant_every_tenant(self, group_name: str) -> None:
        """Seed a reader grant over every tenant for ``group_name``, in its own tenant."""
        tenant_id = TenantId(self._corpus.group(group_name).tenant_id)
        self._store.seed_grant(
            Grant(
                new_grant_id(),
                self._store.group_id(group_name),
                ResourceRef(tenant_id, all_tenants=True),
                GrantRole.READER,
            )
        )

    def round_trips(self) -> int:
        """Return how many reader methods were called."""
        return sum(self._store.calls.values())

    async def break_store(self) -> None:
        """Make every later call raise ``HarborAuthorizationUnavailableError``."""
        self._store.fail = True


@dataclass(frozen=True)
class WorldBackend:
    """Where a SQL permission world lives.

    Attributes:
        owner_url: URL the seeder and the controls write through.
        reader_url: URL the reader under test connects with.
    """

    owner_url: sa.URL
    reader_url: sa.URL


def _enforce_foreign_keys(dbapi_connection: sqlite3.Connection, connection_record: object) -> None:
    """Turn on foreign keys, which SQLite leaves off for every new connection."""
    del connection_record
    dbapi_connection.execute("PRAGMA foreign_keys=ON")


@pytest.fixture
def migrated_sqlite(tmp_path: Path) -> Iterator[sa.Engine]:
    """Yield a sync engine on a SQLite file migrated to head, with foreign keys on."""
    path = tmp_path / "control.db"
    run_migrations(f"sqlite+aiosqlite:///{path}")
    engine = sa.create_engine(f"sqlite:///{path}")
    sa.event.listen(engine, "connect", _enforce_foreign_keys)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest_asyncio.fixture
async def empty_database_url(acl_postgres_admin_url: sa.URL) -> AsyncIterator[sa.URL]:
    """Yield the URL of a new empty database, dropped after the test."""
    admin_url = acl_postgres_admin_url.render_as_string(hide_password=False)
    async with database_from_template(admin_url, EMPTY_TEMPLATE) as url:
        yield sa.make_url(url)


@pytest.fixture
def small_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every Alembic command in the test walk documents in pages of five.

    Alembic loads each revision file by path for every command, so the patch goes on
    the 0054 module of the script directory that the command builds.
    """
    build = ScriptDirectory.from_config

    def from_config(config: Config) -> ScriptDirectory:
        script = build(config)
        migration = script.get_revision(BACKFILL_REVISION)
        assert migration is not None
        monkeypatch.setattr(migration.module, "BATCH_SIZE", BACKFILL_BATCH_SIZE)
        return script

    monkeypatch.setattr(ScriptDirectory, "from_config", from_config)


@pytest.fixture
def acl_login_url(acl_postgres_url: sa.URL) -> LoginUrl:
    """Return a function that lets a migrated role log in to the test database.

    Roles are shared by the whole server, so each call sets a new random password.
    The password is never logged; the URL hides it when printed.
    """

    async def login_url(role: str) -> sa.URL:
        owner_url = acl_postgres_url.render_as_string(hide_password=False)
        return sa.make_url(await enable_login(owner_url, role))

    return login_url


@pytest.fixture(params=WORLD_BACKENDS)
def world_backend(request: pytest.FixtureRequest, tmp_path: Path) -> WorldBackend | None:
    """Return the database a permission world uses, or ``None`` for the in-memory store.

    A sync fixture, so it can request the async PostgreSQL fixtures only for the
    PostgreSQL parameter. They skip, or fail under CI, without a configured server.
    """
    match request.param:
        case "in_memory":
            return None
        case "sqlite":
            path = tmp_path / "control.db"
            shutil.copyfile(request.getfixturevalue("acl_sqlite_template"), path)
            url = sa.make_url(f"sqlite+aiosqlite:///{path}")
            return WorldBackend(owner_url=url, reader_url=url)
        case "postgres":
            return WorldBackend(
                owner_url=request.getfixturevalue("acl_postgres_url"),
                reader_url=request.getfixturevalue("search_login_url"),
            )
        case other:
            raise ValueError(f"unknown world backend {other!r}")


@pytest.fixture
def world_corpus() -> CanaryCorpus:
    """Return the corpus ``permission_world`` loads; a test parametrizes it to load another."""
    return CANARY_CORPUS


@pytest_asyncio.fixture
async def permission_world(
    world_backend: WorldBackend | None, world_corpus: CanaryCorpus
) -> AsyncIterator[PermissionWorld]:
    """Yield the canary corpus behind the parametrized ``PermissionReader``."""
    if world_backend is None:
        yield InMemoryWorld(world_corpus)
        return
    owner = create_control_plane_engine(
        world_backend.owner_url.render_as_string(hide_password=False), poolclass=NullPool
    )
    try:
        world = await SqlCanaryWorld.seed(
            owner, world_corpus, environment="dev", issued_at=CANARY_ISSUED_AT
        )
        world.open_reader(world_backend.reader_url.render_as_string(hide_password=False))
        try:
            yield world
        finally:
            await world.close()
    finally:
        await owner.dispose()


class AdminWorld(Protocol):
    """An ``AccessAdminStore`` and the reader that sees its effects, over the canary corpus.

    Keys are issued at ``CANARY_ISSUED_AT`` in ``dev`` and expire 90 days later.
    """

    @property
    def store(self) -> AccessAdminStore:
        """The admin store under test; read it again after ``break_store``."""
        ...

    @property
    def reader(self) -> PermissionReader:
        """A reader over the same data, to see the effect of a change."""
        ...

    @property
    def raw_keys(self) -> Mapping[str, str]:
        """The raw key of each key name; empty before a bootstrap."""
        ...

    def user_id(self, name: str) -> UserId:
        """Return the ID of the user who owns the personal key ``name``."""
        ...

    def group_id(self, name: str) -> GroupId:
        """Return the ID of the group ``name``."""
        ...

    def key_id(self, name: str) -> ApiKeyId:
        """Return the ID of the key ``name``."""
        ...

    async def audit_rows(self, tenant_id: TenantId) -> list[Mapping[str, object]]:
        """Return the tenant's audit rows, oldest first, as column name to value."""
        ...

    async def row_counts(self) -> Mapping[str, int]:
        """Return the row count of each of the seven access tables; works after ``break_store``."""
        ...

    async def seed_grant(self, grant: Grant) -> None:
        """Store a grant that the admin store refuses to create, such as an ALL grant."""
        ...

    async def break_store(self) -> None:
        """Make every later store call fail as an unreachable store."""
        ...


class InMemoryAdminWorld:
    """``AdminWorld`` over ``InMemoryAccessStore``, which is both store and reader.

    Args:
        memory: The in-memory store.
        raw_keys: The raw key of each key name.
    """

    def __init__(self, memory: InMemoryAccessStore, raw_keys: Mapping[str, str]) -> None:
        self._memory = memory
        self._raw_keys = raw_keys

    @property
    def store(self) -> AccessAdminStore:
        """The in-memory store."""
        return self._memory

    @property
    def reader(self) -> PermissionReader:
        """The in-memory store."""
        return self._memory

    @property
    def raw_keys(self) -> Mapping[str, str]:
        """The raw key of each key name."""
        return self._raw_keys

    def user_id(self, name: str) -> UserId:
        """Return the ID of the user who owns the personal key ``name``."""
        return self._memory.user_id(name)

    def group_id(self, name: str) -> GroupId:
        """Return the ID of the group ``name``."""
        return self._memory.group_id(name)

    def key_id(self, name: str) -> ApiKeyId:
        """Return the ID of the key ``name``."""
        return self._memory.key_id(name)

    async def audit_rows(self, tenant_id: TenantId) -> list[Mapping[str, object]]:
        """Return the tenant's audit entries as rows."""
        return [
            {
                "occurred_at": entry.occurred_at,
                "tenant_id": entry.tenant_id,
                "actor": entry.actor,
                "actor_key_id": entry.actor_key_id,
                "action": entry.action,
                "target_kind": entry.target_kind,
                "target_id": entry.target_id,
                "details": entry.details,
            }
            for entry in self._memory.audit
            if entry.tenant_id == tenant_id
        ]

    async def row_counts(self) -> Mapping[str, int]:
        """Return the row count of each access table."""
        return self._memory.row_counts()

    async def seed_grant(self, grant: Grant) -> None:
        """Store a grant without the checks and the audit entry of a change."""
        self._memory.seed_grant(grant)

    async def break_store(self) -> None:
        """Make every later call raise ``HarborAuthorizationUnavailableError``."""
        self._memory.fail = True


@asynccontextmanager
async def _sql_admin_world(backend: WorldBackend, seed: _SqlSeeder) -> AsyncIterator[SqlAdminWorld]:
    """Seed the backend's database, then yield the SQL admin store and reader over it."""
    owner = create_control_plane_engine(
        backend.owner_url.render_as_string(hide_password=False), poolclass=NullPool
    )
    try:
        canary = await seed(owner)
        canary.open_reader(backend.reader_url.render_as_string(hide_password=False))
        world = SqlAdminWorld(canary, owner)
        try:
            yield world
        finally:
            await world.close()
    finally:
        await owner.dispose()


async def _seed_corpus(owner: AsyncEngine) -> SqlCanaryWorld:
    """Seed the whole canary corpus, with keys issued at ``CANARY_ISSUED_AT``."""
    return await SqlCanaryWorld.seed(
        owner, CANARY_CORPUS, environment="dev", issued_at=CANARY_ISSUED_AT
    )


async def _seed_resources(owner: AsyncEngine) -> SqlCanaryWorld:
    """Seed the canary tenants, projects, sources and documents only."""
    return await SqlCanaryWorld.seed_resources(owner, CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)


@pytest_asyncio.fixture
async def admin_world(world_backend: WorldBackend | None) -> AsyncIterator[AdminWorld]:
    """Yield the canary corpus behind the parametrized ``AccessAdminStore``."""
    if world_backend is None:
        store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS, issued_at=CANARY_ISSUED_AT)
        yield InMemoryAdminWorld(store, raw_keys)
        return
    async with _sql_admin_world(world_backend, _seed_corpus) as world:
        yield world


@pytest_asyncio.fixture
async def resources_only_admin_world(
    world_backend: WorldBackend | None,
) -> AsyncIterator[AdminWorld]:
    """Yield tenants, projects, sources and documents only: the state before a bootstrap."""
    if world_backend is None:
        yield InMemoryAdminWorld(InMemoryAccessStore.resources_only(CANARY_CORPUS), {})
        return
    async with _sql_admin_world(world_backend, _seed_resources) as world:
        yield world
