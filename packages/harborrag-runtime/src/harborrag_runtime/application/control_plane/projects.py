"""Project use cases: list, read, create or update, and delete with its connections.

Project ids are unique across tenants in 2.0.0 storage, so an id another
tenant holds is reported as ``already_exists``. A project is deleted only after every
connection of it is gone, the ones deleted without purge included. A project can be created
again with the same id while a job of the old one still runs, so a pass checks that the
stored row is its job's before it claims a connection or deletes the project.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any
from uuid import uuid4

from harborrag_core.contracts.errors import (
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
from harborrag_core.domain.project_removal import (
    DELETE_PROJECT_JOB,
    is_cascade,
    is_deleting,
    project_delete_job,
)
from harborrag_core.observability.log_events import log_failure
from harborrag_engine.control_plane.connection_views import project_view, resolve_any_version
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.config.connectors.models import ConnectionValidationError, FieldIssue

from .connection_models import ConnectionRuns, GrantsNaming
from .connections import CLAIMABLE_STATUSES, ConnectionService
from .effect_recovery import log_activity
from .grant_guard import refuse_if_granted
from .project_deletes import refuse_if_project_deleting, running_deletes
from .removal_hold import RemovalFailure, removal_error, removal_failure_kind
from .removal_pass import finished_job

logger = logging.getLogger("harborrag.runtime.application.control_plane.projects")

_STILL_DELETED: frozenset[ConnectionStatus] = frozenset({"deleted"})
"""The only status claimed without cascade, so a connection revived since the listing stays."""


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
            ConnectionUnavailableError: The project is being deleted.
            HarborPreconditionFailedError: ``If-Match`` or ``If-None-Match`` does not hold.
            HarborConflictError: Another request created or deleted the project meanwhile, and
                no precondition was sent.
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
            created = await self._create(
                Project(
                    id=project_id,
                    name=name,
                    collection=project_id,
                    tenant_id=tenant_id,
                    description=description or "",
                ),
                create_only=create_only,
            )
            await self._record(created, "created", actor)
            return await self._view(created), True, created.version
        await refuse_if_project_deleting(self._control_plane(), existing)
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

    async def _create(self, project: Project, *, create_only: bool) -> Project:
        """Store a new project, or refuse one that another request created first.

        Args:
            project: The project to store.
            create_only: ``If-None-Match: *`` was sent.

        Returns:
            The stored project.

        Raises:
            HarborPreconditionFailedError: The project exists and ``create_only`` is set.
            HarborConflictError: The project exists.
        """
        try:
            return await self._control_plane().projects.create(project)
        except HarborConflictError as error:
            if create_only:
                raise HarborPreconditionFailedError("project already exists") from error
            raise

    async def delete(
        self, *, tenant_id: str, project_id: str, actor: str, cascade: bool = False
    ) -> str | None:
        """Delete a project; with connections, only as a background cascade.

        Connections deleted without purge do not count as in use. They are purged in
        the request when the project has no other connection, else by the cascade.
        Either way each one is claimed as ``deleting`` first, so it cannot be revived
        while it is purged, and a job is saved first, which stops new access grants on the
        project and writes into it until the delete ends.

        Args:
            tenant_id: Tenant of the project.
            project_id: Project to delete.
            actor: Subject of the caller's token.
            cascade: Remove the project's connections in the background first.

        Returns:
            None when the project was deleted in the request, else the cascade's job id;
            the running cascade's when there is one already.

        Raises:
            HarborNotFoundError: No such project in the tenant.
            HarborInUseError: It has connections and ``cascade`` is false, or access
                grants name it or one of its sources; then ``details["grant_ids"]`` lists
                them.
            HarborAuthorizationUnavailableError: The grants could not be read.
            HarborAlreadyRunningError: One of its connections is ingesting;
                ``details`` names it and the run.
            HarborUnavailableError: A connection deleted without purge could not be
                purged, or a connection appeared meanwhile; the project is kept, so try
                again.
        """
        project = await self._require(tenant_id, project_id)
        if cascade and (running := await self._join_cascade(project)) is not None:
            return running
        await refuse_if_granted(self._grants_naming, project)
        connections = await self._project_connections(project)
        if not connections:
            await self._delete_in_request(project, actor=actor)
            return None
        if not cascade:
            raise _still_in_use(connections)
        for connection in connections:
            await self._connections.refuse_if_running(
                tenant_id,
                connection.source_key,
                f"connection {connection.ref!r} is ingesting",
                connection_ref=connection.ref,
            )
        job = await self._start_job(project, actor=actor, cascade=True)
        for connection in [*await self._deleted_connections(project), *connections]:
            await self._claim(project, connection, job_id=job.id)
        await self._record(project, "deleted", actor)
        self._connections.spawn(self.finish_deletion(project, job_id=job.id))
        return job.id

    async def _join_cascade(self, project: Project) -> str | None:
        """Return the job of the cascade that already deletes the project, if there is one.

        Its pass is started again in case it stopped. One that still runs holds the lease of
        the connection it is on, so the second pass skips that one.
        """
        running = await running_deletes(self._control_plane(), project)
        job = next((job for job in running if is_cascade(job)), None)
        if job is None:
            return None
        self._connections.spawn(self.finish_deletion(project, job_id=job.id))
        return job.id

    async def _start_job(self, project: Project, *, actor: str, cascade: bool) -> Job:
        """Save the delete's job, then check the grants again now that it stops new ones.

        Args:
            project: Project to delete.
            actor: Subject of the caller's token.
            cascade: The delete also removes the project's live connections.

        Returns:
            The running job.

        Raises:
            HarborInUseError: A grant was added meanwhile; the job is failed and nothing
                was removed.
        """
        job = await self._control_plane().jobs.save(
            project_delete_job(
                project, job_id=f"job_{uuid4().hex[:16]}", actor=actor, cascade=cascade
            )
        )
        try:
            await refuse_if_granted(self._grants_naming, project)
        except Exception as error:
            await self._fail(job, error)
            raise
        return job

    async def _fail(self, job: Job, error: Exception) -> None:
        """End a job that still runs as failed, with the reason a pass gave or else ``error``."""
        jobs = self._control_plane().jobs
        stored = await jobs.get(job.id, tenant_ids=frozenset({job.tenant_id}))
        if stored is not None and stored.status == "running":
            reason = stored.last_error or removal_error(error)
            await jobs.save(finished_job(stored, "failed", reason))

    async def _delete_in_request(self, project: Project, *, actor: str) -> None:
        """Delete a project whose only connections are the ones deleted without purge.

        Args:
            project: Project to delete.
            actor: Subject of the caller's token.

        Raises:
            HarborInUseError: An access grant names the project or one of its sources.
            HarborUnavailableError: A connection could not be purged, or was revived or
                created meanwhile; either way it still holds the project.
        """
        kept = await self._deleted_connections(project)
        if kept:
            job = await self._start_job(project, actor=actor, cascade=False)
            try:
                if not await self._purge_deleted_connections(project, kept, job_id=job.id):
                    raise HarborUnavailableError(
                        "a connection of the project could not be removed or was added; try again"
                    )
            except Exception as error:
                await self._fail(job, error)
                raise
        else:
            await self._delete_row(project)
        await self._record(project, "deleted", actor)

    async def finish_deletion(self, project: Project, *, job_id: str) -> None:
        """Remove every connection of the project, then the project itself.

        A pass removes nothing while an access grant names the project or one of its
        sources. The connections deleted without purge are purged first, then the live ones.
        Each is claimed as ``deleting`` before its pass, so none can be revived or
        rewritten while it is removed; one that is ingesting, or already ``deleting``
        for another removal, is left for the next pass. While any connection or the
        project remains, the job stays running with its last error, so the next
        ``resume_deletions`` tries again; it succeeds once this project row is gone, even
        when another project was created with its ID since.

        Args:
            project: Project to remove.
            job_id: The ``delete_project`` job that records the outcome.
        """
        await self._run_pass(job_id, tenant_id=project.tenant_id, project_id=project.id)

    async def resume_deletions(self) -> int:
        """Finish every project delete a previous process left running."""
        jobs = [
            job
            for job in await self._control_plane().jobs.list("running", tenant_ids=None)
            if job.job_type == DELETE_PROJECT_JOB
        ]
        for job in jobs:
            await self._run_pass(job.id, tenant_id=job.tenant_id, project_id=job.project_id)
        return len(jobs)

    async def _run_pass(self, job_id: str, *, tenant_id: str, project_id: str) -> None:
        """Run one pass of the job; a failure is logged and kept on the job while it runs."""
        try:
            current = await self._running_job(job_id, tenant_id=tenant_id)
            if current is None:
                return
            job, project = current
            if is_cascade(job):
                await self._remove(project, job_id=job_id)
            else:
                await self._resume_request(project, job)
        except Exception as error:  # noqa: BLE001 - logged and recorded on the job
            _log_pass_failure(error, job_id=job_id, tenant_id=tenant_id, project_id=project_id)
            jobs = self._control_plane().jobs
            stored = await jobs.get(job_id, tenant_ids=frozenset({tenant_id}))
            if stored is not None and stored.status == "running":
                await jobs.save(replace(stored, last_error=removal_error(error)))

    async def _running_job(self, job_id: str, *, tenant_id: str) -> tuple[Job, Project] | None:
        """Return the job and the project row it deletes, while there is one to delete.

        Once that row is gone, or another project was created with its id, the job is
        ended here and the caller must not remove anything more.
        """
        control_plane = self._control_plane()
        tenants = frozenset({tenant_id})
        job = await control_plane.jobs.get(job_id, tenant_ids=tenants)
        if job is None or job.status != "running":
            return None
        project = await control_plane.projects.get(job.project_id, tenant_ids=tenants)
        if project is not None and is_deleting(job, project):
            return job, project
        await control_plane.jobs.save(finished_job(job, "succeeded"))
        return None

    async def _remove(self, project: Project, *, job_id: str) -> None:
        """Run one pass of the cascade, and finish its job once nothing remains."""
        await refuse_if_granted(self._grants_naming, project)
        for connection in await self._removable_connections(project):
            if connection.status != "deleting" and await self._connections.connection_busy(
                project.tenant_id, connection.source_key
            ):
                continue
            await self._claim(project, connection, job_id=job_id)
            await self._connections.finish_deletion(connection, job_id=job_id, purge=True)
        await self._delete_if_empty(project, job_id=job_id)

    async def _resume_request(self, project: Project, job: Job) -> None:
        """Finish a delete without cascade whose request ended before its job did.

        A connection still ``deleting`` is left to its own recovery, or to the request if
        that still runs. A live connection or an access grant fails the job, because the
        caller has to decide about those, and the project can then be used again.
        """
        connections = await self._project_connections(project)
        if any(connection.status == "deleting" for connection in connections):
            return
        try:
            if connections:
                raise _still_in_use(connections)
            await refuse_if_granted(self._grants_naming, project)
            kept = await self._deleted_connections(project)
            if await self._purge_deleted_connections(project, kept, job_id=job.id):
                await self._record(project, "deleted", str(job.payload["actor"]))
        except HarborInUseError as error:
            await self._control_plane().jobs.save(finished_job(job, "failed", removal_error(error)))

    async def _purge_deleted_connections(
        self, project: Project, kept: list[Connection], *, job_id: str
    ) -> bool:
        """Purge the connections deleted without purge, then delete the project they held.

        Only a row still ``deleted`` is claimed, so a connection revived after the listing,
        even before its claim, is not purged. One whose purge fails goes back to
        ``deleted``, so the next delete of the project purges it again. The pass returns
        it while it still holds the row, so the row never leaves ``deleting`` while
        another pass, such as recovery on another process, may be removing its data.

        Args:
            project: Project to delete.
            kept: Its connections deleted without purge.
            job_id: The delete's job.

        Returns:
            True when the project is deleted; False when a connection still holds it.
        """
        for connection in kept:
            if await self._claim(project, connection, job_id=job_id, only_from=_STILL_DELETED):
                await self._connections.finish_deletion(
                    connection, job_id=job_id, purge=True, failure=RemovalFailure.RESTORE
                )
        return await self._delete_if_empty(project, job_id=job_id)

    async def _claim(
        self,
        project: Project,
        connection: Connection,
        *,
        job_id: str,
        only_from: frozenset[ConnectionStatus] = CLAIMABLE_STATUSES,
    ) -> bool:
        """Claim a listed connection for the job, unless its project row was replaced.

        A claim names the connection by its source key, which a connection of a project
        created again with the same id shares.
        """
        if await self._running_job(job_id, tenant_id=project.tenant_id) is None:
            return False
        return await self._connections.claim_removal(
            connection, job_id=job_id, purge=True, only_from=only_from
        )

    async def _delete_if_empty(self, project: Project, *, job_id: str) -> bool:
        """Delete the project and end its job, unless a connection still holds it.

        A job that cannot be saved once the row is gone is left to recovery, because the
        delete itself is done.

        Args:
            project: Project to delete.
            job_id: The delete's job.

        Returns:
            True when this call deleted the project; False when a connection remains, or
            the job had ended.
        """
        jobs = self._control_plane().jobs
        remaining = await self._removable_connections(project)
        current = await self._running_job(job_id, tenant_id=project.tenant_id)
        if current is None:
            return False
        job, _ = current
        if remaining:
            await jobs.save(replace(job, last_error=job.last_error or "connections remain"))
            return False
        await self._delete_row(project)
        try:
            await jobs.save(finished_job(job, "succeeded"))
        except Exception as error:  # noqa: BLE001 - the project is gone; recovery ends the job
            _log_pass_failure(
                error, job_id=job_id, tenant_id=project.tenant_id, project_id=project.id
            )
        return True

    async def _delete_row(self, project: Project) -> None:
        """Delete the project row, naming the access grants when they keep it.

        Args:
            project: Project to delete.

        Raises:
            HarborInUseError: A connection or an access grant still names the project.
        """
        try:
            await self._control_plane().projects.delete(
                project.id, tenant_ids=frozenset({project.tenant_id})
            )
        except HarborInUseError:
            await refuse_if_granted(self._grants_naming, project)
            raise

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


def _still_in_use(connections: list[Connection]) -> HarborInUseError:
    """Return the refusal of a delete without cascade, which names the connections."""
    return HarborInUseError(
        "the project still has connections; use cascade=true",
        details={"connection_refs": [connection.ref for connection in connections]},
    )


def _log_pass_failure(error: Exception, *, job_id: str, tenant_id: str, project_id: str) -> None:
    """Log why a pass over a project being deleted stopped."""
    log_failure(
        logger,
        "control_plane.project_removal_failed",
        error,
        removal_failure_kind(error),
        job_id=job_id,
        tenant_id=tenant_id,
        project_id=project_id,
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
