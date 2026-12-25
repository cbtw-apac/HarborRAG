"""The project and connection services over one set of repositories, for the delete tests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_core.domain.job import Job
from harborrag_core.domain.project import Project
from harborrag_core.security.canary_corpus import TENANT_A
from harborrag_runtime.application.control_plane.connection_models import (
    ConnectionKey,
    GrantsNaming,
)
from harborrag_runtime.application.control_plane.connections import ConnectionService
from harborrag_runtime.application.control_plane.projects import ProjectService
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.testing.connection_fakes import JIRA_WRITE, Removal, Runs, Submitter

LIVE_KEY: Final = ConnectionKey(TENANT_A, "demo", "demo-tickets")
KEPT_KEY: Final = ConnectionKey(TENANT_A, "demo", "demo-wiki")
"""A connection the tests delete without purge, so its row stays."""
FIRST_CREATED_AT: Final = datetime(2026, 1, 1, tzinfo=UTC)
"""When the first project ``demo`` was created, long before any other row of a test."""


@dataclass
class PausedRemoval(Removal):
    """Removal double a test can hold while it purges a connection.

    Attributes:
        started: Set once a removal began.
        go_on: What a removal waits for; set until a test clears it.
    """

    started: asyncio.Event = field(default_factory=asyncio.Event)
    go_on: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        """Let every removal through until a test clears ``go_on``."""
        self.go_on.set()

    async def remove(self, **kwargs: object) -> None:
        """Wait for ``go_on``, then record the call, and fail once when configured to."""
        self.started.set()
        await self.go_on.wait()
        await super().remove(**kwargs)


@dataclass(frozen=True)
class ProjectWorld:
    """The services under test and what they were built from.

    Attributes:
        projects: The project service.
        connections: The connection service its cascade removes connections through.
        control_plane: The repositories both use.
        removal: What a connection's data is removed with.
    """

    projects: ProjectService
    connections: ConnectionService
    control_plane: ControlPlaneRepositories
    removal: PausedRemoval

    async def create(
        self, name: str, *, live: bool = False, kept: bool = False, first: bool = True
    ) -> Project:
        """Store project ``demo`` with the connections asked for, and return its row.

        Args:
            name: The project's name, which tells two projects ``demo`` apart.
            live: Also store the live connection ``LIVE_KEY``.
            kept: Also store ``KEPT_KEY`` and delete it without purge.
            first: The project is the one created at ``FIRST_CREATED_AT``; otherwise it is
                created now.
        """
        times = {"created_at": FIRST_CREATED_AT} if first else {}
        await self.control_plane.projects.create(
            Project(id="demo", name=name, collection="demo", tenant_id=TENANT_A, **times)
        )
        if kept:
            await self.connections.put(KEPT_KEY, JIRA_WRITE, actor="u")
            await self.connections.delete(KEPT_KEY, actor="u")
            await self.connections.aclose()
        if live:
            await self.connections.put(LIVE_KEY, JIRA_WRITE, actor="u")
        self.removal.calls.clear()
        self.removal.started.clear()
        project = await self.project()
        assert project is not None
        return project

    async def project(self) -> Project | None:
        """Return the stored project ``demo``, or None."""
        return await self.control_plane.projects.get("demo", tenant_ids=None)

    async def delete(self, *, cascade: bool) -> str | None:
        """Ask for the delete of project ``demo``."""
        return await self.projects.delete(
            tenant_id=TENANT_A, project_id="demo", actor="u_ops", cascade=cascade
        )

    async def delete_jobs(self) -> dict[str, Job]:
        """Return every job that deletes a project, by ID."""
        jobs = await self.control_plane.jobs.list(tenant_ids=None)
        return {job.id: job for job in jobs if job.job_type == "delete_project"}

    async def connection_statuses(self) -> dict[str, str]:
        """Return the status of every stored connection by ID, deleted ones included."""
        live, _ = await self.control_plane.connections.list(tenant_ids=None)
        kept, _ = await self.control_plane.connections.list(tenant_ids=None, status="deleted")
        return {connection.connection_id: connection.status for connection in [*live, *kept]}


def project_world(
    control_plane: ControlPlaneRepositories, *, grants_naming: GrantsNaming | None = None
) -> ProjectWorld:
    """Build both services over ``control_plane``.

    Args:
        control_plane: The repositories the services read and write.
        grants_naming: Names the access grants on a project; ``None`` skips the check.

    Returns:
        The services with the doubles they were built from.
    """
    runs, removal = Runs(), PausedRemoval()

    async def provide_runs() -> Runs:
        return runs

    connections = ConnectionService(
        control_plane=lambda: control_plane,
        runs=provide_runs,
        ingestions=Submitter(runs),
        removal=lambda: removal,  # type: ignore[arg-type,return-value]  # records the calls only
        destination_policy=DestinationPolicy(),
        instance_id="test",
        settings=RuntimeSettings(),
        grants_naming=grants_naming,
    )
    projects = ProjectService(
        control_plane=lambda: control_plane,
        runs=provide_runs,
        connections=connections,
        grants_naming=grants_naming,
    )
    return ProjectWorld(projects, connections, control_plane, removal)
