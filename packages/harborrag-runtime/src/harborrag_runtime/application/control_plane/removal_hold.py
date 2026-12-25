"""One removal pass's hold on a connection, and the steps that end the removal under it.

Those steps retire the connection's secrets and its row. A pass holds the lease
``connection-removal:<tenant>:<source_key>``, which every API process shares. It renews the
lease before each step, and every ``REMOVAL_LEASE_RENEW_SECONDS`` while a step runs, and
each time re-reads the row: it goes on only while the row is still ``deleting`` for its job.
Only the holder moves the row out of ``deleting``, so no other pass can still be removing
a connection's data or secrets when a ``put`` revives it. A step that outlives a lost
hold, or a renewal that failed, is cancelled, and the pass waits for it to stop before it
lets the lease go. The one gap left is a process that stalls longer than the lease
between two renewals: for that step it can overlap the next holder.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from harborrag_core.contracts.errors import (
    HarborAlreadyRunningError,
    HarborInUseError,
    HarborUnavailableError,
)
from harborrag_core.domain.connection import Connection, ConnectionStatus
from harborrag_core.observability.log_events import FailureKind
from harborrag_core.security.secret_refs import stored_refs
from harborrag_runtime.composition import ControlPlaneRepositories

from .effect_recovery import retire_refs

REMOVAL_LEASE_TTL_SECONDS: Final = 60.0
"""How long a removal pass keeps its hold without renewing it."""
REMOVAL_LEASE_RENEW_SECONDS: Final = 20.0
"""How often a removal pass renews its hold while one step runs."""
_DELETING: frozenset[ConnectionStatus] = frozenset({"deleting"})
"""The only status a pass retires or restores a row from."""


class RemovalFailure(StrEnum):
    """What a failed removal pass does with the row it holds.

    Attributes:
        RETRY: Leave the row ``deleting``, so recovery runs the pass again.
        RESTORE: Return the row to ``deleted``, the status it had before a purge of a
            deleted connection claimed it.
    """

    RETRY = "retry"
    RESTORE = "restore"


def removal_error(error: Exception) -> str:
    """Return what a job records about a failed removal.

    A refusal because something is still in use says what to release, in words written
    here; of any other error only the type is safe to store.
    """
    return str(error) if isinstance(error, HarborInUseError) else type(error).__name__


def removal_failure_kind(error: Exception) -> FailureKind:
    """Return how a failed removal is logged: with a traceback unless it only has to wait.

    It waits while something still uses or ingests what it removes, a cleanup is left, or
    a store is unreachable. Any other error may be a bug, so the log says where it came
    from.
    """
    from harborrag_runtime.ingestion.maintenance.connection_removal import (
        ConnectionRemovalIncompleteError,
    )

    waits = isinstance(
        error,
        HarborInUseError
        | HarborAlreadyRunningError
        | HarborUnavailableError
        | ConnectionRemovalIncompleteError,
    )
    return FailureKind.EXPECTED if waits else FailureKind.UNEXPECTED


def removal_job_id(connection: Connection) -> str:
    """Return the job of the removal that marked the row ``deleting``; ``""`` for none."""
    return str((connection.status_detail or {}).get("job_id", ""))


@dataclass(frozen=True, slots=True)
class RemovalHold:
    """A removal pass's lease on one connection, checked against its row.

    Attributes:
        control_plane: Repositories that hold the lease and the row.
        tenant_id: Tenant of the connection.
        source_key: The connection's source key.
        job_id: The removal the row must still be ``deleting`` for.
        holder: This pass's name in the lease, unique to the pass.
    """

    control_plane: ControlPlaneRepositories
    tenant_id: str
    source_key: str
    job_id: str
    holder: str

    @property
    def lease(self) -> str:
        """Return the lease name, one per connection."""
        return f"connection-removal:{self.tenant_id}:{self.source_key}"

    async def current(self) -> Connection | None:
        """Renew the lease, then return the row while it is still this removal's.

        Returns:
            The row, ``deleting`` for ``job_id``; None when another pass holds the
            lease, or the row is gone, revived, retired or claimed by another removal.
        """
        if not await self.control_plane.leases.try_acquire(
            self.lease, self.holder, ttl_seconds=REMOVAL_LEASE_TTL_SECONDS
        ):
            return None
        row = await self.control_plane.connections.get_by_source_key(
            tenant_id=self.tenant_id, source_key=self.source_key
        )
        if row is None or row.status != "deleting" or removal_job_id(row) != self.job_id:
            return None
        return row

    async def run(self, step: Callable[[], Awaitable[object]]) -> bool:
        """Run ``step`` while the hold lasts, renewing it until the step ends.

        Args:
            step: Starts one step of the removal.

        Returns:
            True when the step finished under the hold; False when the hold was lost
            before it started or while it ran, in which case it was cancelled.

        Raises:
            Exception: Whatever the step raised.
        """
        if await self.current() is None:
            return False
        task = asyncio.ensure_future(step())
        try:
            while not await _finished_within(task, REMOVAL_LEASE_RENEW_SECONDS):
                if await self.current() is None:
                    return False
            await task
            return True
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def retire_secrets(self, connection: Connection) -> None:
        """Retire the secrets of the connection and of every saved revision of it.

        Args:
            connection: The connection being removed.

        Raises:
            HarborUnavailableError: A secret could be neither deleted nor queued for it.
                The revisions may be all that names it, so they have to stay.
        """
        refs = set(stored_refs(connection.credentials))
        revisions = self.control_plane.connection_revisions
        if revisions is not None:
            for snapshot in await revisions.list_for_source(
                tenant_id=connection.tenant_id, source_key=connection.source_key
            ):
                refs.update(ref for ref in snapshot.secret_refs if ref.startswith("secret://"))
        if await retire_refs(self.control_plane, sorted(refs), tenant_id=connection.tenant_id):
            raise HarborUnavailableError("a stored secret of the connection could not be retired")

    async def retire_row(self, connection: Connection, *, purge: bool) -> None:
        """Delete the row after a purge; otherwise keep it, hidden, with status ``deleted``.

        Call it through ``run``; only a row still ``deleting`` changes.

        Args:
            connection: The connection whose removal ends.
            purge: The removal dropped the Postgres history, so the row goes too.
        """
        connections = self.control_plane.connections
        if purge:
            await connections.delete(
                tenant_id=connection.tenant_id,
                project_id=connection.project_id,
                connection_id=connection.connection_id,
                only_from=_DELETING,
            )
            return
        await connections.set_status(
            tenant_id=connection.tenant_id,
            source_key=connection.source_key,
            status="deleted",
            detail={"job_id": self.job_id},
            only_from=_DELETING,
        )

    async def release(self) -> None:
        """Let the lease lapse now if this pass still holds it."""
        await self.control_plane.leases.release(self.lease, self.holder)


async def _finished_within(task: asyncio.Future[object], seconds: float) -> bool:
    """Wait up to ``seconds`` for ``task`` and report whether it has ended."""
    done, _ = await asyncio.wait({task}, timeout=seconds)
    return bool(done)
