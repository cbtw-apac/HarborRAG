"""Repository ports for control-plane aggregates (plan §6 tables).

One Protocol per aggregate, async because every real implementation is
I/O-bound (SQLAlchemy async, ST5). App/runtime layers depend on these,
never on the adapter classes.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol, TypeVar

from harborrag_core.contracts.events import HarborEvent
from harborrag_core.domain.activity import ActivityEntry
from harborrag_core.domain.connection import Connection, ConnectionPutOutcome, ConnectionStatus
from harborrag_core.domain.connection_snapshot import ConnectionSnapshot
from harborrag_core.domain.graph_conflict import ConflictAction, ConflictStatus, GraphConflict
from harborrag_core.domain.job import Job, JobStatus
from harborrag_core.domain.member import Member
from harborrag_core.domain.pending_effect import PendingControlPlaneEffect
from harborrag_core.domain.project import Project
from harborrag_core.domain.provider import Provider
from harborrag_core.domain.schedule import (
    EndedRun,
    Schedule,
    ScheduleFilter,
    SchedulePause,
    ScheduleSlot,
)
from harborrag_core.domain.settings import WorkspaceSettings
from harborrag_core.security.context import AccessContext


class ProjectRepositoryPort(Protocol):
    """CRUD for projects (plan §5.1).

    ``tenant_ids`` on every read/delete is the caller's allowed tenant scope:
    ``None`` means unrestricted and is reserved for trusted system/internal
    callers, never a convenience default -- every application-facing caller
    (e.g. an API route) must pass its principal's actual scope explicitly.
    """

    async def list(self, *, tenant_ids: frozenset[str] | None) -> list[Project]:
        """Projects visible to ``tenant_ids``, unpaginated."""

    async def has_any(self) -> bool:
        """Whether any tenant stores a project, including one that ``list`` leaves out.

        ``list`` may skip a stored project that fails validation, so an empty listing does
        not mean an empty store.
        """

    async def get(self, project_id: str, *, tenant_ids: frozenset[str] | None) -> Project | None:
        """One project by id within ``tenant_ids``, or None."""

    async def create(self, project: Project) -> Project:
        """Persist a new project and return it.

        Args:
            project: The project; its ID is unique across all tenants.

        Returns:
            The stored project at version 1.

        Raises:
            HarborConflictError: A project already has this ID, for example one that another
                request created after the caller looked.
        """

    async def update(self, project: Project, *, expected_version: int | None = None) -> Project:
        """Persist changes to an existing project, advance its version and return it.

        Args:
            project: The project with its changes.
            expected_version: Fail unless the stored version equals this value.

        Returns:
            The stored project with its new version.

        Raises:
            HarborPreconditionFailedError: ``expected_version`` is not the stored version, or
                the project is gone.
            HarborConflictError: The project is gone and no ``expected_version`` was given.
        """

    async def delete(self, project_id: str, *, tenant_ids: frozenset[str] | None) -> None:
        """Remove a project within ``tenant_ids``; cascading tombstones are the engine's job.

        Args:
            project_id: Project to remove.
            tenant_ids: Allowed tenant scope; ``None`` is unrestricted.

        Raises:
            HarborInUseError: A connection still belongs to the project.
        """


class ConnectionRepositoryPort(Protocol):
    """Persistence for editable connections (``sources`` table).

    A connection is addressed by ``(tenant_id, project_id, connection_id)``;
    ingestion addresses it by ``(tenant_id, source_key)``. ``put`` is the only
    write that changes configuration and advances ``version``. See
    ``ProjectRepositoryPort`` for ``tenant_ids``.

    A connection deleted without purge keeps its row with status ``deleted``, because
    its documents still name the row's ``id`` as their source. Every read hides such a
    row except ``list`` with ``status="deleted"``. The row keeps its ``source_key``.
    """

    async def get(
        self, *, tenant_id: str, project_id: str, connection_id: str
    ) -> Connection | None:
        """One connection by its public identity, or None when it is missing or deleted."""

    async def get_by_source_key(self, *, tenant_id: str, source_key: str) -> Connection | None:
        """One connection by the key ingestion stores on documents and scopes.

        Returns None when the connection is missing or deleted.
        """

    async def get_by_id(
        self, connection_pk: str, *, tenant_ids: frozenset[str] | None
    ) -> Connection | None:
        """One connection by internal id within ``tenant_ids``, or None if missing or deleted."""

    async def list(  # noqa: PLR0913 - the spec's list filters plus paging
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
        """Connections needing attention first, then by project and ``connection_id``.

        Args:
            tenant_ids: Allowed tenant scope; ``None`` is unrestricted.
            project_id: Keep one project only.
            source_type: Keep one source type only.
            status: Keep one status only. ``None`` keeps every status but ``deleted``.
            limit: Page size; ``None`` returns every match on one page.
            cursor: ``next_cursor`` from the previous page.
            scheduled: ``True`` keeps connections with a schedule that is not paused,
                ``False`` keeps the others; ``None`` keeps both.

        Returns:
            The page and the cursor of the next page, or ``None`` on the last one.

        Raises:
            HarborValidationError: ``cursor`` is malformed.
        """

    async def put(
        self,
        connection: Connection,
        *,
        expected_version: int | None = None,
        expected_status: ConnectionStatus | None = None,
        create_only: bool = False,
    ) -> tuple[Connection, ConnectionPutOutcome]:
        """Create or overwrite a connection, advancing ``version`` on overwrite.

        A put over a deleted connection revives it as a create: it keeps the stored
        internal id, so documents labelled with the source stay valid, and its version
        keeps counting, so a version read before the delete never matches. Revival
        keeps the stored ``source_type`` too, so it refuses another one.

        A put never writes over a connection that is being deleted. A revival applies
        only while the row is still ``deleted`` and an overwrite only while it is
        neither ``deleting`` nor ``deleted``, because ``set_status`` does not advance
        the version: a removal that claims the row between the read and the write
        makes the put fail as a concurrent write.

        Args:
            connection: The connection to store. On overwrite or revival its internal
                id, ``source_key`` and creation stamps are taken from the stored row.
            expected_version: Fail unless the stored version equals this value. A
                deleted connection fails as a missing one.
            expected_status: Require this status at write time; a deleted connection
                fails as a missing one. Preserve the latest status detail when the
                status itself is unchanged.
            create_only: Fail when the connection already exists and is not deleted.

        Returns:
            The stored connection and whether it was created or overwritten.

        Raises:
            HarborPreconditionFailedError: ``expected_version`` or ``create_only``
                does not hold, including a concurrent writer or removal winning the
                race.
            HarborImmutableFieldError: The put would revive a deleted connection with
                another ``source_type``.
            HarborConflictError: ``source_key`` is already used in the tenant.
        """

    async def set_status(
        self,
        *,
        tenant_id: str,
        source_key: str,
        status: ConnectionStatus,
        detail: dict[str, Any] | None = None,
        only_from: frozenset[ConnectionStatus] | None = None,
    ) -> bool:
        """Record a status change without touching ``version``.

        Unlike the reads, it also reaches a row with status ``deleted``. A removal
        claims a row by moving it to ``deleting`` with ``only_from`` set to every other
        status, which a ``put`` cannot write over. A caller that retires a row passes
        ``only_from=frozenset({"deleting"})``, so a connection revived in the meantime
        stays visible.

        Args:
            tenant_id: Owning tenant.
            source_key: Connection to update.
            status: New status.
            detail: Machine-readable explanation, e.g. field errors.
            only_from: Change the status only when the current one is in this set.

        Returns:
            True when a row matched and changed; False when none has ``source_key`` or
            its status is not in ``only_from``.
        """

    async def delete(
        self,
        *,
        tenant_id: str,
        project_id: str,
        connection_id: str,
        only_from: frozenset[ConnectionStatus] | None = None,
    ) -> None:
        """Remove the row, deleted or not; a missing row is a no-op.

        Args:
            tenant_id: Owning tenant.
            project_id: Project of the connection.
            connection_id: Connection to remove.
            only_from: Remove the row only when its status is in this set; a removal
                passes ``{"deleting"}`` so it never drops a connection revived since.
        """


class ConnectionRevisionRepositoryPort(Protocol):
    """Immutable connection snapshots, one per content fingerprint.

    Submission saves the snapshot a run starts with; workers build connectors
    from it, so a later edit never changes a run that is already going.
    """

    async def save(self, snapshot: ConnectionSnapshot) -> None:
        """Store ``snapshot`` under its fingerprint; saving it again is a no-op."""

    async def get(self, *, tenant_id: str, fingerprint: str) -> ConnectionSnapshot | None:
        """The snapshot with this fingerprint in the tenant, or None."""

    async def list_for_source(self, *, tenant_id: str, source_key: str) -> list[ConnectionSnapshot]:
        """Every stored snapshot of one connection, oldest first."""

    async def delete_for_source(self, *, tenant_id: str, source_key: str) -> None:
        """Delete every stored snapshot of one connection; deleting none is a no-op."""


class JobRepositoryPort(Protocol):
    """Read/persist jobs and their event streams (plan §5.3, §6 job_events).

    See ``ProjectRepositoryPort`` for ``tenant_ids``.
    """

    async def list(
        self,
        status: JobStatus | None = None,
        source_id: str | None = None,
        *,
        tenant_ids: frozenset[str] | None,
    ) -> list[Job]:
        """Jobs visible to ``tenant_ids``, filtered by status and/or source."""

    async def get(self, job_id: str, *, tenant_ids: frozenset[str] | None) -> Job | None:
        """One job by id within ``tenant_ids``, or None."""

    async def save(self, job: Job) -> Job:
        """Insert or update a job row, but never set a finished job back.

        A caller may hold an older copy of a job that has ended since. Saving it as
        ``queued`` or ``running`` changes nothing. A finished job can still be saved with
        another finished status.

        Args:
            job: The job to store.

        Returns:
            The stored job: ``job``, or the finished one it would have set back.
        """

    async def append_event(self, job_id: str, event: HarborEvent) -> None:
        """Append to the job's ordered event log (WS reconnect replay source)."""

    async def count_by_status(self, *, tenant_ids: frozenset[str] | None) -> dict[str, int]:
        """Job counts within ``tenant_ids`` grouped by status (dashboard metrics)."""


class ActivityRepositoryPort(Protocol):
    """Append-only audit feed (plan §5.5). See ``ProjectRepositoryPort`` for ``tenant_ids``."""

    async def append(self, entry: ActivityEntry) -> None:
        """Write one audit row; entries are never mutated or deleted."""

    async def list(
        self, limit: int = 50, *, tenant_ids: frozenset[str] | None
    ) -> list[ActivityEntry]:
        """Most recent entries within ``tenant_ids``, newest first."""


class SettingsRepositoryPort(Protocol):
    """Single-document workspace settings (plan §5.5).

    NOT tenant-scoped, despite ``WorkspaceSettings`` carrying a ``tenant_id``.
    Neither method takes a scope and the SQL adapter addresses
    one fixed row, so in a multi-tenant deployment every tenant reads and
    overwrites the same document.

    Closing this needs a unique constraint on ``workspace_settings.tenant_id``
    and a migration to split the existing row, so it is a schema decision
    rather than a code change. Until then, treat the document as workspace-wide
    and do not store anything tenant-specific in it.
    """

    async def get(self) -> WorkspaceSettings:
        """The settings document (empty document if never written)."""

    async def put(self, settings: WorkspaceSettings) -> WorkspaceSettings:
        """Replace the settings document and return it."""


class ProviderRepositoryPort(Protocol):
    """Model provider registry (plan §5.5). See ``ProjectRepositoryPort`` for ``tenant_ids``."""

    async def list(self, *, tenant_ids: frozenset[str] | None) -> list[Provider]:
        """Registered providers visible to ``tenant_ids``."""

    async def get(self, provider_id: str, *, tenant_ids: frozenset[str] | None) -> Provider | None:
        """One provider by id within ``tenant_ids``, or None."""

    async def save(self, provider: Provider) -> Provider:
        """Insert or update (upsert) a provider."""

    async def delete(self, provider_id: str, *, tenant_ids: frozenset[str] | None) -> None:
        """Remove a provider registration within ``tenant_ids``."""


class MemberRepositoryPort(Protocol):
    """Workspace members and their RBAC roles (plan §8.1).

    See ``ProjectRepositoryPort`` for ``tenant_ids``, which only ``list`` and ``delete``
    take. ``get_by_subject`` is the identity-bootstrap lookup that finds which tenants a
    subject belongs to, so it cannot itself be scoped by tenant.
    """

    async def list(self, *, tenant_ids: frozenset[str] | None) -> list[Member]:
        """Members visible to ``tenant_ids``."""

    async def get_by_subject(self, subject: str) -> Member | None:
        """Look up a member by auth subject (JWT sub), or None."""

    async def save(self, member: Member) -> Member:
        """Insert or update a membership row."""

    async def delete(self, member_id: str, *, tenant_ids: frozenset[str] | None) -> None:
        """Remove a member within ``tenant_ids``."""


class PendingEffectRepositoryPort(Protocol):
    """Durable retry queue for control-plane side effects (ML2 recoverability hardening).

    Secret retirement and audit logging enqueue failed post-commit effects.
    Erasure enqueues intent before deleting canonical identifiers, retaining
    the keys needed to recover interrupted work across stores. The recovery drain
    retries each pending row and calls ``complete`` once the retry succeeds;
    a row that keeps failing simply stays pending for the next drain pass.
    """

    async def enqueue(self, effect: PendingControlPlaneEffect) -> None:
        """Durably record replayable work before its recovery identifiers are lost."""

    async def list_pending(
        self, *, limit: int = 100, after: PendingControlPlaneEffect | None = None
    ) -> list[PendingControlPlaneEffect]:
        """Read one page of pending effects, oldest first.

        Args:
            limit: Maximum effects to return.
            after: Last effect of the previous page, exclusive, which may be completed since;
                ``None`` for the first page.

        Returns:
            The effects in ``(created_at, id)`` order.
        """

    async def complete(self, effect_id: str) -> None:
        """Remove an effect once its retry has succeeded; a no-op if already gone."""


class LeaseRepositoryPort(Protocol):
    """Named, time-boxed singleton leases (ML2 multi-process hardening).

    Backs leader election for background loops that must run on at most
    one process at a time even when the API is scaled to multiple
    processes/replicas (e.g. the ingestion progress bridge) -- everything
    the ``InProcessEventBus`` docstrings assume but nothing enforces.
    """

    async def try_acquire(self, name: str, holder: str, *, ttl_seconds: float) -> bool:
        """Acquire or renew ``name`` for ``holder``.

        True if ``holder`` now owns the lease (either it already did, or the
        previous holder's lease had lapsed); False if another holder's lease
        is still live. A holder that stops calling this simply lets its
        lease expire after ``ttl_seconds``, letting another holder take over.
        """

    async def release(self, name: str, holder: str) -> None:
        """Let ``name`` lapse now if ``holder`` still owns it; another holder's lease stays."""


class GraphConflictRepositoryPort(Protocol):
    """Durable queue of graph disagreements awaiting human resolution (plan §5.5).

    v1 is record-only: ``resolve`` persists the chosen action and closes the
    conflict; it does not itself mutate FalkorDB (see ``GraphConflict``'s
    docstring for why). ``report`` exists for future conflict-detection code
    or manual seeding -- nothing calls it yet.
    """

    async def report(self, conflict: GraphConflict) -> GraphConflict:
        """Durably record a newly detected conflict."""

    async def list(
        self,
        *,
        tenant_ids: frozenset[str] | None,
        status: ConflictStatus | None = None,
        cursor: str | None,
        limit: int,
    ) -> tuple[list[GraphConflict], str | None]:
        """Conflicts within ``tenant_ids``, newest-detected first.

        ``status`` narrows to only-open or only-resolved; omitted, both are
        returned. Returns ``(items, next_cursor)``; ``next_cursor`` is
        ``None`` once the caller has walked the whole set.
        """

    async def get(
        self, conflict_id: str, *, tenant_ids: frozenset[str] | None
    ) -> GraphConflict | None:
        """One conflict by id within ``tenant_ids``, or None."""

    async def resolve(
        self,
        conflict_id: str,
        *,
        action: ConflictAction,
        resolved_by: str,
        tenant_ids: frozenset[str] | None,
    ) -> GraphConflict:
        """Close a conflict with the chosen action.

        Raises ``HarborNotFoundError`` if missing within ``tenant_ids``,
        ``HarborConflictError`` if already resolved.
        """


TRepository_co = TypeVar("TRepository_co", covariant=True)


class ScheduleRepositoryPort(Protocol):
    """Schedules and their recent slots, addressed by ``(tenant_id, schedule_id)``.

    Only ``put``, ``set_paused`` and a resume through ``set_paused`` advance
    ``version``. Slot records, failure counts, the next slot time and the queue
    marker change without it, so they never invalidate an operator's ETag.
    """

    async def get(self, *, tenant_id: str, schedule_id: str) -> Schedule | None:
        """One schedule, or None."""

    async def page(
        self, *, tenant_id: str, filters: ScheduleFilter, limit: int, cursor: str | None
    ) -> tuple[list[Schedule], str | None]:
        """A page of the tenant's schedules, newest first.

        Args:
            tenant_id: Tenant to list.
            filters: Fields to match; ``None`` fields are not filtered.
            limit: Page size.
            cursor: ``next_cursor`` from the previous page.

        Returns:
            The page and the cursor of the next page, or ``None`` on the last one.

        Raises:
            HarborValidationError: ``cursor`` is malformed.
        """

    async def list_for_connection(
        self, *, tenant_id: str, project_id: str, connection_id: str
    ) -> list[Schedule]:
        """Every schedule that acts on one connection, unpaginated."""

    async def next_runs(
        self, *, tenant_id: str, connections: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], datetime]:
        """The earliest ``next_run_at`` among each connection's schedules that are not paused.

        Args:
            tenant_id: Tenant of the connections.
            connections: ``(project_id, connection_id)`` of each connection to look up.

        Returns:
            The earliest next slot time by ``(project_id, connection_id)``; a connection
            with no such schedule, or none with a stored next slot time, is absent.
        """

    async def put(
        self, schedule: Schedule, *, expected_version: int | None, create_only: bool
    ) -> tuple[Schedule, bool]:
        """Create or overwrite a schedule's configuration.

        An overwrite keeps the stored pause, failure count, next slot time, queue
        marker, slots and creation stamps, and advances ``version``.

        Args:
            schedule: The configuration to store.
            expected_version: Fail unless the stored version equals this value.
            create_only: Fail when the schedule already exists.

        Returns:
            The stored schedule and whether this call created it.

        Raises:
            ScheduleIdTakenError: ``create_only`` and the schedule exists.
            HarborPreconditionFailedError: ``expected_version`` does not hold, or the
                schedule does not exist while ``expected_version`` is set.
        """

    async def set_paused(
        self, *, tenant_id: str, schedule_id: str, paused: SchedulePause | None, actor: str
    ) -> Schedule | None:
        """Pause or resume a schedule; a call that changes nothing returns it unchanged.

        Resuming also clears ``consecutive_failures``, and pausing clears
        ``next_run_at``. A change advances ``version`` and records ``actor`` as
        ``updated_by``.

        Args:
            tenant_id: Tenant that owns the schedule.
            schedule_id: Schedule to change.
            paused: Why, by whom and when it is paused, or None to resume it.
            actor: Subject recorded as ``updated_by`` when the schedule changes.

        Returns:
            The stored schedule, or None when it does not exist.
        """

    async def set_next_run_at(
        self, *, tenant_id: str, schedule_id: str, next_run_at: datetime | None
    ) -> None:
        """Store the next slot time read from the timer; a missing schedule is a no-op."""

    async def record_run_outcome(
        self, *, tenant_id: str, schedule_id: str, failed: bool, run: EndedRun | None
    ) -> int:
        """Count a failed run, or reset the count after a successful one.

        A run is counted once: repeating the call with it changes nothing, also after any
        number of other runs were counted or the schedule was resumed. A run submitted
        before the schedule was created belongs to a deleted schedule with the same ID,
        so it changes nothing either.

        A counted success also moves ``last_success_at`` forward, never back, to the run's
        ``completed_at``, or to the current time when that is unknown.

        Args:
            tenant_id: Tenant that owns the schedule.
            schedule_id: Schedule whose run ended.
            failed: The run failed; False resets the count.
            run: The run, or None for a start that was refused before it had one, which
                every call counts.

        Returns:
            ``consecutive_failures`` as stored after the call; 0 for a missing schedule.
        """

    async def claim_queue(self, *, tenant_id: str, schedule_id: str, due_at: datetime) -> bool:
        """Mark that a slot waits for the connection's run, unless another one does.

        A mark older than ``QUEUE_WAIT_LIMIT`` plus an hour no longer holds the place,
        so a slot whose release was lost cannot block queueing for good. A mark that names
        no slot, as releases before 2.1.0 stored it, holds the place like any other.

        Args:
            tenant_id: Tenant that owns the schedule.
            schedule_id: Schedule whose slot waits.
            due_at: When the slot came due, which names it.

        Returns:
            Whether the slot now holds the place; False also when the slot is already
            recorded, since a slot settled as failed must not wait, or when the
            schedule is missing.
        """

    async def release_queue(
        self, *, tenant_id: str, schedule_id: str, due_at: datetime | None
    ) -> None:
        """Clear the waiting-slot mark of one slot; another slot keeps its own.

        A mark that names no slot was stored by a release before 2.1.0. It is cleared too,
        unless it was set before ``due_at``, when this slot could not have set it yet.

        Args:
            tenant_id: Tenant that owns the schedule.
            schedule_id: Schedule whose slot no longer waits.
            due_at: When the slot came due, which names it. None, from a slot that a
                release before 2.1.0 was giving up, clears only a mark that names no slot.
        """

    async def record_slot(
        self,
        *,
        tenant_id: str,
        schedule_id: str,
        slot: ScheduleSlot,
        started_at: datetime | None = None,
    ) -> None:
        """Append a slot and keep only the newest ``RECENT_SLOT_LIMIT``; a missing schedule is a no-op.

        A ``started`` slot also moves ``last_run_at`` forward, never back.

        Args:
            tenant_id: Tenant that owns the schedule.
            schedule_id: Schedule whose slot came due.
            slot: The slot to append.
            started_at: When the slot's run was submitted; None uses the current time.
                Ignored unless the slot ``started``.
        """

    async def recent_slots(
        self, *, tenant_id: str, schedule_ids: Sequence[str], limit: int
    ) -> dict[str, list[ScheduleSlot]]:
        """The newest ``limit`` slots of each schedule, newest first; absent ids map to nothing."""

    async def delete(self, *, tenant_id: str, schedule_id: str) -> bool:
        """Remove the schedule and its slots; return whether a row existed."""


class TenantScopedRepositoryProvider(Protocol[TRepository_co]):
    """Bind a repository surface to one authenticated tenant context.

    Existing repositories remain source-compatible. Multi-tenant composition
    should obtain them through this capability; the returned view must expose
    only records matching ``access.tenant_id`` and stamp that tenant on writes.
    """

    def for_access(self, access: AccessContext) -> TRepository_co:
        """Return the repository view bound to ``access.tenant_id``."""
