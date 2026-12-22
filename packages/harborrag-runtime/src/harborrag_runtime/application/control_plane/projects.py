"""Project use cases: list, read, create or update, and delete with its connections.

Project ids are unique across tenants in 2.0.0 storage, so an id another
tenant holds is reported as ``already_exists``. A project is deleted only after every
connection of it is gone, the ones deleted without purge included.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, Final
from uuid import uuid4

from harborrag_core.contracts.errors import (
    HarborAlreadyRunningError,
    HarborConflictError,
    HarborInUseError,
    HarborNotFoundError,
    HarborPreconditionFailedError,
    HarborUnavailableError,
    HarborValidationError,
)
from harborrag_core.domain.activity import ActivityEntry
from harborrag_core.domain.connection import CONNECTION_ID_PATTERN, Connection, ConnectionStatus
from harborrag_core.domain.job import Job
from harborrag_core.domain.project import Project
from harborrag_core.observability.log_events import FailureKind, log_failure
from harborrag_engine.control_plane.connection_views import project_view, resolve_any_version
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.config.connectors.models import ConnectionValidationError, FieldIssue

from .connection_models import ConnectionRuns, GrantsNaming
from .connections import ConnectionService
from .effect_recovery import log_activity
from .grant_guard import refuse_if_granted
from .removal_hold import RemovalFailure, removal_error
from .removal_pass import finished_job

logger = logging.getLogger("harborrag.runtime.application.control_plane.projects")

_NO_JOB: Final = ""
"""Job ID of a purge that runs inside the delete request, which no job records."""
_STILL_DELETED: frozenset[ConnectionStatus] = frozenset({"deleted"})
"""The only status a request purge claims, so a connection revived since it was listed stays."""


class ProjectIdTakenError(HarborConflictError):
    """The project id is already used by another tenant."""

    error_code = "already_exists"


class ProjectService:
    """Facade over projects and the cascade that removes their connections.

    Args:
        control_plane: Returns the control-plane repositories.
        runs: Returns the run registry of connections.
        connections: Connection service the removal cascade deletes through.
        grants_naming: Names the access grants on a project or its sources, so a delete
            they would block is refused up front; ``None`` when no access store is wired.
    """

    def __init__(
        self,
        *,
        control_plane: Callable[[], ControlPlaneRepositories],
        runs: Callable[[], Awaitable[ConnectionRuns]],
        connections: ConnectionService,
        grants_naming: GrantsNaming | None = None,
    ) -> None:
        self._control_plane = control_plane
        self._runs = runs
        self._connections = connections
        self._grants_naming = grants_naming

    async def list_page(
        self,
        *,
        tenant_id: str,
        query: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Return one page of the tenant's projects ordered by id, optionally name-filtered."""
        after = _decode_cursor(cursor) if cursor else ""
        projects = sorted(
            (
                project
                for project in await self._control_plane().projects.list(
                    tenant_ids=frozenset({tenant_id})
                )
                if project.id > after and (not query or query.casefold() in project.name.casefold())
            ),
            key=lambda project: project.id,
        )
        page = projects[:limit]
        next_cursor = _encode_cursor(page[-1].id) if len(projects) > limit else None
        return [await self._view(project) for project in page], next_cursor

    async def get(self, *, tenant_id: str, project_id: str) -> tuple[dict[str, Any], int]:
        """Return a project's view and version.

        Args:
            tenant_id: Tenant of the project.
            project_id: Project to read.

        Returns:
            The API view with connection and document counts, and the version.

        Raises:
            HarborNotFoundError: No such project in the tenant.
        """
        project = await self._require(tenant_id, project_id)
        return await self._view(project), project.version

    async def put(  # noqa: PLR0913 - one body plus its preconditions
        self,
        *,
        tenant_id: str,
        project_id: str,
        name: str,
        description: str | None,
        actor: str,
        expected_version: int | None = None,
        create_only: bool = False,
    ) -> tuple[dict[str, Any], bool, int]:
        """Create or update a project.

        A body that changes nothing stores nothing: the version stays and no activity
        entry is written, but a stale ``If-Match`` still fails.

        Args:
            tenant_id: Tenant of the project.
            project_id: Project to write; it must match the ``connection_id`` pattern.
            name: Display name; it must not be blank.
            description: Free text, or None for none.
            actor: Subject of the caller's token.
            expected_version: ``If-Match`` version, when sent.
            create_only: ``If-None-Match: *`` was sent.

        Returns:
            The view, whether it was created, and the stored version.

        Raises:
            ConnectionValidationError: ``project_id`` breaks the id pattern.
            HarborValidationError: ``name`` is blank.
            ProjectIdTakenError: Another tenant already uses ``project_id``, or a stored row
                holds it that no longer builds as a project, such as one in tenant ``*``.
            HarborPreconditionFailedError: ``If-Match`` or ``If-None-Match`` does not hold.
        """
        if not CONNECTION_ID_PATTERN.fullmatch(project_id):
            raise ConnectionValidationError(
                [FieldIssue("project_id", "must match ^[a-z0-9][a-z0-9_-]{0,62}$")]
            )
        if not name.strip():
            raise HarborValidationError("name must not be empty")
        projects = self._control_plane().projects
        try:
            existing = await projects.get(project_id, tenant_ids=None)
        except (TypeError, ValueError):
            raise ProjectIdTakenError(f"project id {project_id!r} is already used") from None
        if existing is not None and existing.tenant_id != tenant_id:
            raise ProjectIdTakenError(f"project id {project_id!r} is already used")
        if existing is None:
            if expected_version is not None:
                raise HarborPreconditionFailedError("project does not exist")
            created = await projects.create(
                Project(
                    id=project_id,
                    name=name,
                    collection=project_id,
                    tenant_id=tenant_id,
                    description=description or "",
                )
            )
            await self._record(created, "created", actor)
            return await self._view(created), True, created.version
        if create_only:
            raise HarborPreconditionFailedError("project already exists")
        replacement = replace(existing, name=name, description=description or "")
        expected = resolve_any_version(expected_version, existing.version)
        if replacement.name == existing.name and replacement.description == existing.description:
            if expected is not None and expected != existing.version:
                raise HarborPreconditionFailedError("project changed since it was read")
            return await self._view(existing), False, existing.version
        updated = await projects.update(replacement, expected_version=expected)
        await self._record(updated, "updated", actor)
        return await self._view(updated), False, updated.version

    async def delete(
        self, *, tenant_id: str, project_id: str, actor: str, cascade: bool = False
    ) -> str | None:
        """Delete a project; with connections, only as a background cascade.

        Connections deleted without purge do not count as in use. They are purged in
        the request when the project has no other connection, else by the cascade.
        Either way each one is claimed as ``deleting`` first, so it cannot be revived
        while it is purged.

        Args:
            tenant_id: Tenant of the project.
            project_id: Project to delete.
            actor: Subject of the caller's token.
            cascade: Remove the project's connections in the background first.

        Returns:
            None when the empty project was deleted, else the cascade's job id.

        Raises:
            HarborNotFoundError: No such project in the tenant.
            HarborInUseError: It has connections and ``cascade`` is false, or access
                grants name it or one of its sources; then ``details["grant_ids"]`` lists
                them.
            HarborAuthorizationUnavailableError: The grants could not be read.
            HarborAlreadyRunningError: One of its connections is ingesting.
            HarborUnavailableError: A connection deleted without purge could not be
                purged, or a connection appeared meanwhile; the project is kept, so try
                again.
        """
        control_plane = self._control_plane()
        project = await self._require(tenant_id, project_id)
        await refuse_if_granted(self._grants_naming, project)
        connections = await self._project_connections(project)
        if not connections:
            await self._purge_deleted_connections(project)
            await control_plane.projects.delete(project_id, tenant_ids=frozenset({tenant_id}))
            await self._record(project, "deleted", actor)
            return None
        if not cascade:
            raise HarborInUseError(
                "the project still has connections; use cascade=true",
                details={"connection_refs": [connection.ref for connection in connections]},
            )
        for connection in connections:
            if await self._connections.connection_busy(tenant_id, connection.source_key):
                raise HarborAlreadyRunningError(
                    f"connection {connection.ref!r} is ingesting",
                    details={"connection_ref": connection.ref},
                )
        job = await control_plane.jobs.save(
            Job(
                id=f"job_{uuid4().hex[:16]}",
                source_id=project_id,
                project_id=project_id,
                job_type="delete_project",
                tenant_id=tenant_id,
                status="running",
                payload={"project": project_id, "actor": actor},
            )
        )
        try:  # again, now that the running job stops the store from adding a grant
            await refuse_if_granted(self._grants_naming, project)
        except Exception as error:
            await control_plane.jobs.save(finished_job(job, "failed", removal_error(error)))
            raise
        for connection in [*await self._deleted_connections(project), *connections]:
            await self._connections.claim_removal(connection, job_id=job.id, purge=True)
        await self._record(project, "deleted", actor)
        self._connections.spawn(self.finish_deletion(project, job_id=job.id))
        return job.id

    async def finish_deletion(self, project: Project, *, job_id: str) -> None:
        """Remove every connection of the project, then the project itself.

        A pass removes nothing while an access grant names the project or one of its
        sources. The connections deleted without purge are purged first, then the live ones.
        Each is claimed as ``deleting`` before its pass, so none can be revived or
        rewritten while it is removed; one that is ingesting, or already ``deleting``
        for another removal, is left for the next pass. While any connection or the
        project remains, the job stays running with its last error, so the next
        ``resume_deletions`` tries again; it succeeds only once the project row is gone.

        Args:
            project: Project to remove.
            job_id: The ``delete_project`` job that records the outcome.
        """
        try:
            await self._remove(project, job_id=job_id)
        except Exception as error:  # noqa: BLE001 - logged and recorded on the job
            log_failure(
                logger,
                "control_plane.project_removal_failed",
                error,
                FailureKind.EXPECTED,
                job_id=job_id,
                tenant_id=project.tenant_id,
                project_id=project.id,
            )
            jobs = self._control_plane().jobs
            job = await jobs.get(job_id, tenant_ids=frozenset({project.tenant_id}))
            if job is not None:
                await jobs.save(replace(job, last_error=removal_error(error)))

    async def _remove(self, project: Project, *, job_id: str) -> None:
        """Run one pass of the cascade, and finish its job once nothing remains."""
        control_plane = self._control_plane()
        await refuse_if_granted(self._grants_naming, project)
        for connection in await self._removable_connections(project):
            if connection.status != "deleting" and await self._connections.connection_busy(
                project.tenant_id, connection.source_key
            ):
                continue
            await self._connections.claim_removal(connection, job_id=job_id, purge=True)
            await self._connections.finish_deletion(connection, job_id=job_id, purge=True)
        remaining = await self._removable_connections(project)
        job = await control_plane.jobs.get(job_id, tenant_ids=frozenset({project.tenant_id}))
        if remaining:
            if job is not None:
                await control_plane.jobs.save(
                    replace(job, status="running", last_error="connections remain")
                )
            return
        await control_plane.projects.delete(project.id, tenant_ids=frozenset({project.tenant_id}))
        if job is not None:
            await control_plane.jobs.save(finished_job(job, "succeeded"))

    async def resume_deletions(self) -> int:
        """Finish every project cascade a previous process left running."""
        control_plane = self._control_plane()
        jobs = [
            job
            for job in await control_plane.jobs.list("running", tenant_ids=None)
            if job.job_type == "delete_project"
        ]
        for job in jobs:
            project = await control_plane.projects.get(
                job.project_id, tenant_ids=frozenset({job.tenant_id})
            )
            if project is not None:
                await self.finish_deletion(project, job_id=job.id)
            else:
                await control_plane.jobs.save(finished_job(job, "succeeded"))
        return len(jobs)

    async def _require(self, tenant_id: str, project_id: str) -> Project:
        """Return the project or raise not found."""
        project = await self._control_plane().projects.get(
            project_id, tenant_ids=frozenset({tenant_id})
        )
        if project is None:
            raise HarborNotFoundError(f"project {project_id!r} not found")
        return project

    async def _project_connections(self, project: Project) -> list[Connection]:
        """Every connection of the project, except those deleted without purge."""
        connections, _ = await self._control_plane().connections.list(
            tenant_ids=frozenset({project.tenant_id}), project_id=project.id
        )
        return connections

    async def _deleted_connections(self, project: Project) -> list[Connection]:
        """Return the project's connections deleted without purge, kept for their documents."""
        connections, _ = await self._control_plane().connections.list(
            tenant_ids=frozenset({project.tenant_id}), project_id=project.id, status="deleted"
        )
        return connections

    async def _removable_connections(self, project: Project) -> list[Connection]:
        """Every connection that must go before the project, the deleted ones first."""
        return [
            *await self._deleted_connections(project),
            *await self._project_connections(project),
        ]

    async def _purge_deleted_connections(self, project: Project) -> None:
        """Claim and purge the project's connections deleted without purge, in this request.

        Only a row still ``deleted`` is claimed, so a connection revived after the listing,
        even before its claim, is not purged. One whose purge fails goes back to
        ``deleted``, so the next delete of the project purges it again. The pass returns
        it while it still holds the row, so the row never leaves ``deleting`` while
        another pass, such as recovery on another process, may be removing its data.

        Args:
            project: Project about to be deleted.

        Raises:
            HarborUnavailableError: One could not be purged, or a connection was revived
                or created meanwhile; either way it still holds the project.
        """
        for connection in await self._deleted_connections(project):
            if await self._connections.claim_removal(
                connection, job_id=_NO_JOB, purge=True, only_from=_STILL_DELETED
            ):
                await self._connections.finish_deletion(
                    connection, job_id=_NO_JOB, purge=True, failure=RemovalFailure.RESTORE
                )
        if await self._removable_connections(project):
            raise HarborUnavailableError(
                "a connection of the project could not be removed or was added; try again"
            )

    async def _view(self, project: Project) -> dict[str, Any]:
        """Return the API view with connection and document counts."""
        connections = await self._project_connections(project)
        runs = await self._runs()
        documents = 0
        for connection in connections:
            documents += await runs.connection_document_count(
                tenant_id=project.tenant_id, connection_id=connection.source_key
            )
        return project_view(project, connections=len(connections), documents=documents)

    async def _record(self, project: Project, verb: str, actor: str) -> None:
        """Append an audit entry for a project write."""
        await log_activity(
            self._control_plane(),
            ActivityEntry(
                id=f"act_{uuid4().hex}",
                tenant_id=project.tenant_id,
                actor=actor,
                verb=verb,
                entity_type="project",
                entity_id=project.id,
                summary=f"{verb.capitalize()} project {project.id!r}",
            ),
        )


def _encode_cursor(project_id: str) -> str:
    """Opaque cursor after ``project_id``."""
    payload = json.dumps({"after": project_id}).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(value: str) -> str:
    """Project id a cursor points after.

    Args:
        value: Cursor from a previous page.

    Returns:
        The project id the next page starts after.

    Raises:
        HarborValidationError: The cursor is malformed.
    """
    try:
        payload = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        return str(payload["after"])
    except (KeyError, TypeError, ValueError) as error:
        raise HarborValidationError("project cursor is invalid", {"field": "cursor"}) from error
