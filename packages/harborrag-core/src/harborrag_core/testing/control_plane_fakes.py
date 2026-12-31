"""In-memory control-plane repository fakes.

Split out of fakes.py to keep that file under the repo's file-length gate;
these are the tenant-scoped ProjectRepositoryPort/ConnectionRepositoryPort/... test
doubles used by both the test suite and local/dev composition.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborImmutableFieldError,
    HarborPreconditionFailedError,
)
from harborrag_core.contracts.events import HarborEvent
from harborrag_core.domain.activity import ActivityEntry
from harborrag_core.domain.connection import (
    KEPT_SOURCE_TYPE_REFUSAL,
    Connection,
    ConnectionPutOutcome,
    ConnectionStatus,
)
from harborrag_core.domain.connection_paging import (
    connection_sort_key,
    decode_connection_cursor,
    encode_connection_cursor,
)
from harborrag_core.domain.connection_snapshot import ConnectionSnapshot
from harborrag_core.domain.job import Job, JobStatus, would_reopen
from harborrag_core.domain.member import Member
from harborrag_core.domain.pending_effect import PendingControlPlaneEffect
from harborrag_core.domain.project import Project
from harborrag_core.domain.provider import Provider
from harborrag_core.domain.settings import WorkspaceSettings
from harborrag_core.testing.control_plane_fakes_graph_conflicts import (
    FakeGraphConflictRepository as FakeGraphConflictRepository,
)


def _in_scope(tenant_id: str, tenant_ids: frozenset[str] | None) -> bool:
    """Mirror the Sql* repositories' tenant filter: None means unrestricted."""
    return tenant_ids is None or tenant_id in tenant_ids


def _is_live(connection: Connection) -> bool:
    """Whether reads show the connection; one deleted without purge is hidden."""
    return connection.status != "deleted"


def _live_copy(connection: Connection | None) -> Connection | None:
    """Return a copy of ``connection`` for a read, or None when it is missing or deleted."""
    return deepcopy(connection) if connection is not None and _is_live(connection) else None


def _refuse_source_type_change(stored: Connection, connection: Connection) -> None:
    """Refuse to revive a deleted connection as another source type, as SQL does."""
    if stored.source_type != connection.source_type:
        raise HarborImmutableFieldError(KEPT_SOURCE_TYPE_REFUSAL, field="source_type")


@dataclass(slots=True)
class FakeProjectRepository:
    """Dict-backed ProjectRepositoryPort for tests and local composition."""

    projects: dict[str, Project] = field(default_factory=dict)

    async def list(self, *, tenant_ids: frozenset[str] | None) -> list[Project]:
        """Projects visible to ``tenant_ids`` (None: unrestricted), in insertion order."""
        return [p for p in self.projects.values() if _in_scope(p.tenant_id, tenant_ids)]

    async def has_any(self) -> bool:
        """Whether any project is stored."""
        return bool(self.projects)

    async def get(self, project_id: str, *, tenant_ids: frozenset[str] | None) -> Project | None:
        """Project by id within ``tenant_ids``, or None."""
        project = self.projects.get(project_id)
        if project is None or not _in_scope(project.tenant_id, tenant_ids):
            return None
        return project

    async def create(self, project: Project) -> Project:
        """Store a new project at version 1."""
        if project.id in self.projects:
            raise HarborConflictError(f"project {project.id!r} already exists")
        project.version = 1
        self.projects[project.id] = project
        return project

    async def update(self, project: Project, *, expected_version: int | None = None) -> Project:
        """Overwrite an existing project and advance its version."""
        stored = self.projects.get(project.id)
        if expected_version is not None and (stored is None or stored.version != expected_version):
            raise HarborPreconditionFailedError("project version does not match")
        if stored is None:
            raise HarborConflictError(f"project {project.id!r} no longer exists")
        project.version = stored.version + 1
        self.projects[project.id] = project
        return project

    async def delete(self, project_id: str, *, tenant_ids: frozenset[str] | None) -> None:
        """Drop the project if present within ``tenant_ids``."""
        project = self.projects.get(project_id)
        if project is not None and _in_scope(project.tenant_id, tenant_ids):
            del self.projects[project_id]


@dataclass(slots=True)
class FakeConnectionRepository:
    """Dict-backed ConnectionRepositoryPort mirroring the SQL adapter's rules.

    A connection with status ``deleted`` stays stored but is hidden from every read
    except a list of that status, and ``put`` revives it. ``put`` never writes over a
    ``deleting`` connection, as SQL's status-guarded swap refuses to.

    Attributes:
        connections: Stored connections by internal id, deleted ones included.
        active_schedules: ``(tenant_id, project_id, connection_id)`` of each connection
            with a schedule that is not paused, standing in for the schedules table.
    """

    connections: dict[str, Connection] = field(default_factory=dict)
    active_schedules: set[tuple[str, str, str]] = field(default_factory=set)

    def _find(self, tenant_id: str, project_id: str, connection_id: str) -> Connection | None:
        """Return the stored connection with this public identity, deleted or not."""
        return next(
            (
                c
                for c in self.connections.values()
                if (c.tenant_id, c.project_id, c.connection_id)
                == (tenant_id, project_id, connection_id)
            ),
            None,
        )

    def _find_by_source_key(self, tenant_id: str, source_key: str) -> Connection | None:
        """Return the stored connection holding ``source_key``, deleted or not."""
        return next(
            (
                c
                for c in self.connections.values()
                if c.tenant_id == tenant_id and c.source_key == source_key
            ),
            None,
        )

    async def get(
        self, *, tenant_id: str, project_id: str, connection_id: str
    ) -> Connection | None:
        """Connection by public identity, as a copy."""
        return _live_copy(self._find(tenant_id, project_id, connection_id))

    async def get_by_source_key(self, *, tenant_id: str, source_key: str) -> Connection | None:
        """Connection by ``source_key``, as a copy."""
        return _live_copy(self._find_by_source_key(tenant_id, source_key))

    async def get_by_id(
        self, connection_pk: str, *, tenant_ids: frozenset[str] | None
    ) -> Connection | None:
        """Connection by internal id within ``tenant_ids``, as a copy."""
        found = self.connections.get(connection_pk)
        if found is None or not _in_scope(found.tenant_id, tenant_ids):
            return None
        return _live_copy(found)

    async def list(  # noqa: PLR0913 - mirrors the port's filters
        self,
        *,
        tenant_ids: frozenset[str] | None,
        project_id: str | None = None,
        source_type: str | None = None,
        status: ConnectionStatus | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        scheduled: bool | None = None,
    ) -> tuple[list[Connection], str | None]:
        """Attention-first keyset page, as copies."""
        after = decode_connection_cursor(cursor) if cursor else None
        matches = sorted(
            (
                c
                for c in self.connections.values()
                if _in_scope(c.tenant_id, tenant_ids)
                and (project_id is None or c.project_id == project_id)
                and (source_type is None or c.source_type == source_type)
                and (_is_live(c) if status is None else c.status == status)
                and (scheduled is None or self._scheduled(c) == scheduled)
                and (after is None or connection_sort_key(c) > after)
            ),
            key=connection_sort_key,
        )
        if limit is None or len(matches) <= limit:
            return [deepcopy(c) for c in matches], None
        page = matches[:limit]
        return [deepcopy(c) for c in page], encode_connection_cursor(connection_sort_key(page[-1]))

    def _scheduled(self, connection: Connection) -> bool:
        """Whether the connection has a schedule that is not paused."""
        key = (connection.tenant_id, connection.project_id, connection.connection_id)
        return key in self.active_schedules

    async def put(
        self,
        connection: Connection,
        *,
        expected_version: int | None = None,
        expected_status: ConnectionStatus | None = None,
        create_only: bool = False,
    ) -> tuple[Connection, ConnectionPutOutcome]:
        """Create, revive or overwrite with the SQL adapter's precondition semantics."""
        stored = self._find(connection.tenant_id, connection.project_id, connection.connection_id)
        if stored is None or not _is_live(stored):
            if expected_version is not None or expected_status is not None:
                raise HarborPreconditionFailedError("connection does not exist")
            if stored is not None:
                _refuse_source_type_change(stored, connection)
                return self._overwrite(stored, connection), "created"
            if self._find_by_source_key(connection.tenant_id, connection.source_key):
                raise HarborConflictError("source_key is already used in this tenant")
            created = deepcopy(replace(connection, version=1))
            self.connections[created.id] = created
            return deepcopy(created), "created"
        if create_only:
            raise HarborPreconditionFailedError("connection already exists")
        if expected_version is not None and expected_version != stored.version:
            raise HarborPreconditionFailedError("connection version does not match")
        if stored.status == "deleting" or (
            expected_status is not None
            and (stored.status, stored.id) != (expected_status, connection.id)
        ):
            raise HarborPreconditionFailedError("connection changed during the write")
        if expected_status is not None and connection.status == expected_status:
            connection = replace(connection, status_detail=stored.status_detail)
        return self._overwrite(stored, connection), "overwritten"

    def _overwrite(self, stored: Connection, connection: Connection) -> Connection:
        """Store ``connection`` over ``stored``, keeping its identity and creation stamps."""
        updated = deepcopy(
            replace(
                connection,
                id=stored.id,
                source_key=stored.source_key,
                created_by=stored.created_by,
                created_at=stored.created_at,
                version=stored.version + 1,
            )
        )
        self.connections[stored.id] = updated
        return deepcopy(updated)

    async def set_status(
        self,
        *,
        tenant_id: str,
        source_key: str,
        status: ConnectionStatus,
        detail: dict[str, Any] | None = None,
        only_from: frozenset[ConnectionStatus] | None = None,
    ) -> bool:
        """Change status in place without touching ``version``."""
        for connection in self.connections.values():
            if connection.tenant_id == tenant_id and connection.source_key == source_key:
                if only_from is not None and connection.status not in only_from:
                    return False
                connection.status = status
                connection.status_detail = detail
                return True
        return False

    async def delete(
        self,
        *,
        tenant_id: str,
        project_id: str,
        connection_id: str,
        only_from: frozenset[ConnectionStatus] | None = None,
    ) -> None:
        """Drop the connection if present and, with ``only_from``, in one of those statuses."""
        found = self._find(tenant_id, project_id, connection_id)
        if found is not None and (only_from is None or found.status in only_from):
            del self.connections[found.id]


@dataclass(slots=True)
class FakeConnectionRevisionRepository:
    """Dict-backed ConnectionRevisionRepositoryPort."""

    revisions: dict[tuple[str, str], ConnectionSnapshot] = field(default_factory=dict)

    async def save(self, snapshot: ConnectionSnapshot) -> None:
        """Store the snapshot once per fingerprint."""
        self.revisions.setdefault((snapshot.tenant_id, snapshot.fingerprint), snapshot)

    async def get(self, *, tenant_id: str, fingerprint: str) -> ConnectionSnapshot | None:
        """The snapshot with this fingerprint, or None."""
        return self.revisions.get((tenant_id, fingerprint))

    async def list_for_source(self, *, tenant_id: str, source_key: str) -> list[ConnectionSnapshot]:
        """Snapshots of one connection in insertion order."""
        return [
            snapshot
            for (tenant, _), snapshot in self.revisions.items()
            if tenant == tenant_id and snapshot.source_key == source_key
        ]

    async def delete_for_source(self, *, tenant_id: str, source_key: str) -> None:
        """Drop the snapshots of one connection."""
        for snapshot in await self.list_for_source(tenant_id=tenant_id, source_key=source_key):
            del self.revisions[(tenant_id, snapshot.fingerprint)]


@dataclass(slots=True)
class FakeJobRepository:
    """Dict-backed JobRepositoryPort with per-job event logs."""

    jobs: dict[str, Job] = field(default_factory=dict)
    events: dict[str, list[HarborEvent]] = field(default_factory=dict)

    async def list(
        self,
        status: JobStatus | None = None,
        source_id: str | None = None,
        *,
        tenant_ids: frozenset[str] | None,
    ) -> list[Job]:
        """Jobs visible to ``tenant_ids`` (None: unrestricted), filtered by status and/or source."""
        result = [job for job in self.jobs.values() if _in_scope(job.tenant_id, tenant_ids)]
        if status is not None:
            result = [job for job in result if job.status == status]
        if source_id is not None:
            result = [job for job in result if job.source_id == source_id]
        return result

    async def get(self, job_id: str, *, tenant_ids: frozenset[str] | None) -> Job | None:
        """Job by id within ``tenant_ids``, or None."""
        job = self.jobs.get(job_id)
        if job is None or not _in_scope(job.tenant_id, tenant_ids):
            return None
        return job

    async def save(self, job: Job) -> Job:
        """Insert or overwrite a job, but never set a finished one back."""
        stored = self.jobs.get(job.id)
        if stored is not None and would_reopen(stored=stored.status, saved=job.status):
            return stored
        self.jobs[job.id] = job
        return job

    async def append_event(self, job_id: str, event: HarborEvent) -> None:
        """Append to the job's ordered event log."""
        self.events.setdefault(job_id, []).append(event)

    async def count_by_status(self, *, tenant_ids: frozenset[str] | None) -> dict[str, int]:
        """Job counts within ``tenant_ids`` grouped by status."""
        counts: dict[str, int] = {}
        for job in self.jobs.values():
            if _in_scope(job.tenant_id, tenant_ids):
                counts[job.status] = counts.get(job.status, 0) + 1
        return counts


@dataclass(slots=True)
class FakeActivityRepository:
    """List-backed ActivityRepositoryPort (append-only)."""

    entries: list[ActivityEntry] = field(default_factory=list)

    async def append(self, entry: ActivityEntry) -> None:
        """Record one audit entry; a no-op if this id was already recorded.

        Mirrors the real table's primary key on id: a pending effect replay
        (possibly raced by two recovery drains) reuses the original entry's
        id, so a second append of the same id must not create a duplicate.
        """
        if any(existing.id == entry.id for existing in self.entries):
            return
        self.entries.append(entry)

    async def list(
        self, limit: int = 50, *, tenant_ids: frozenset[str] | None
    ) -> list[ActivityEntry]:
        """Newest entries within ``tenant_ids`` first.

        Sorts by ``created_at``, as the SQL repository does, so entries seeded out of
        order still come back newest first.
        """
        scoped = [e for e in self.entries if _in_scope(e.tenant_id, tenant_ids)]
        return sorted(scoped, key=lambda e: e.created_at, reverse=True)[:limit]


@dataclass(slots=True)
class FakePendingEffectRepository:
    """Dict-backed PendingEffectRepositoryPort."""

    effects: dict[str, PendingControlPlaneEffect] = field(default_factory=dict)

    async def enqueue(self, effect: PendingControlPlaneEffect) -> None:
        """Record a failed side effect for later retry."""
        self.effects[effect.id] = effect

    async def list_pending(
        self, *, limit: int = 100, after: PendingControlPlaneEffect | None = None
    ) -> list[PendingControlPlaneEffect]:
        """Oldest-first pending effects after ``after``, for the recovery drain.

        Sorted by (created_at, id) rather than insertion/dict order to match
        SqlPendingEffectRepository.list_pending -- otherwise a test seeding
        effects out of timestamp order could pass here while the real drain
        would process them in a different sequence.
        """
        ordered = sorted(self.effects.values(), key=lambda effect: (effect.created_at, effect.id))
        if after is not None:
            ordered = [
                effect
                for effect in ordered
                if (effect.created_at, effect.id) > (after.created_at, after.id)
            ]
        return ordered[:limit]

    async def complete(self, effect_id: str) -> None:
        """Drop the effect once its retry has succeeded; a no-op if already gone."""
        self.effects.pop(effect_id, None)


@dataclass(slots=True)
class FakeSettingsRepository:
    """Single-document SettingsRepositoryPort."""

    settings: WorkspaceSettings = field(
        default_factory=lambda: WorkspaceSettings(tenant_id="DEFAULT")
    )

    async def get(self) -> WorkspaceSettings:
        """The current settings document."""
        return self.settings

    async def put(self, settings: WorkspaceSettings) -> WorkspaceSettings:
        """Replace the settings document."""
        self.settings = settings
        return settings


@dataclass(slots=True)
class FakeProviderRepository:
    """Dict-backed ProviderRepositoryPort."""

    providers: dict[str, Provider] = field(default_factory=dict)

    async def list(self, *, tenant_ids: frozenset[str] | None) -> list[Provider]:
        """Providers visible to ``tenant_ids`` (None: unrestricted)."""
        return [p for p in self.providers.values() if _in_scope(p.tenant_id, tenant_ids)]

    async def get(self, provider_id: str, *, tenant_ids: frozenset[str] | None) -> Provider | None:
        """Provider by id within ``tenant_ids``, or None."""
        provider = self.providers.get(provider_id)
        if provider is None or not _in_scope(provider.tenant_id, tenant_ids):
            return None
        return provider

    async def save(self, provider: Provider) -> Provider:
        """Insert or overwrite a provider."""
        self.providers[provider.id] = provider
        return provider

    async def delete(self, provider_id: str, *, tenant_ids: frozenset[str] | None) -> None:
        """Drop the provider if present within ``tenant_ids``."""
        provider = self.providers.get(provider_id)
        if provider is not None and _in_scope(provider.tenant_id, tenant_ids):
            del self.providers[provider_id]


@dataclass(slots=True)
class FakeLeaseRepository:
    """Dict-backed LeaseRepositoryPort; mirrors SqlLeaseRepository's conditional update."""

    leases: dict[str, tuple[str, datetime]] = field(default_factory=dict)

    async def try_acquire(self, name: str, holder: str, *, ttl_seconds: float) -> bool:
        """Acquire or renew ``name`` for ``holder`` unless another live holder owns it."""
        now = utc_now()
        current_holder, expires_at = self.leases.get(name, ("", now))
        if current_holder != holder and expires_at > now:
            return False
        self.leases[name] = (holder, now + timedelta(seconds=ttl_seconds))
        return True

    async def release(self, name: str, holder: str) -> None:
        """Let ``name`` lapse now if ``holder`` still owns it."""
        current_holder, _ = self.leases.get(name, ("", utc_now()))
        if current_holder == holder:
            self.leases[name] = (holder, utc_now())


@dataclass(slots=True)
class FakeMemberRepository:
    """Dict-backed MemberRepositoryPort."""

    members: dict[str, Member] = field(default_factory=dict)

    async def list(self, *, tenant_ids: frozenset[str] | None) -> list[Member]:
        """Members visible to ``tenant_ids`` (None: unrestricted)."""
        return [m for m in self.members.values() if _in_scope(m.tenant_id, tenant_ids)]

    async def get_by_subject(self, subject: str) -> Member | None:
        """Member by auth subject, or None."""
        for member in self.members.values():
            if member.subject == subject:
                return member
        return None

    async def save(self, member: Member) -> Member:
        """Insert or overwrite a member."""
        self.members[member.id] = member
        return member

    async def delete(self, member_id: str, *, tenant_ids: frozenset[str] | None) -> None:
        """Drop the member if present within ``tenant_ids``."""
        member = self.members.get(member_id)
        if member is not None and _in_scope(member.tenant_id, tenant_ids):
            del self.members[member_id]
