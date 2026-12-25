"""Finds the running deletes of a project, and refuses writes into it meanwhile.

``harborrag_core.domain.project_removal`` decides which jobs count, for the access store too.
"""

from __future__ import annotations

from harborrag_core.domain.job import Job
from harborrag_core.domain.project import Project
from harborrag_core.domain.project_removal import is_deleting
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.ingestion.connections import ConnectionUnavailableError


async def running_deletes(control_plane: ControlPlaneRepositories, project: Project) -> list[Job]:
    """Return the running jobs that delete this very project row."""
    jobs = await control_plane.jobs.list(
        "running", source_id=project.id, tenant_ids=frozenset({project.tenant_id})
    )
    return [job for job in jobs if is_deleting(job, project)]


async def refuse_if_project_deleting(
    control_plane: ControlPlaneRepositories, project: Project
) -> None:
    """Refuse a write into a project whose delete would take what is written.

    Args:
        control_plane: Repositories that hold the jobs.
        project: The stored project.

    Raises:
        ConnectionUnavailableError: A delete of the project is running.
    """
    if await running_deletes(control_plane, project):
        raise ConnectionUnavailableError(f"project {project.id!r} is being deleted")
