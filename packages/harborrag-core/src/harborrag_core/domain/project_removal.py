"""The job that deletes a project, and the rule for which project row it is about.

A project ID is free again once its project is deleted, so a job names its project by ID
and by the time that row was created. Whoever asks whether a project is being deleted
calls ``is_deleting``, so that every caller gets the same answer.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final

from .job import Job
from .project import Project

DELETE_PROJECT_JOB: Final = "delete_project"
"""The job type of a project's delete."""
_CASCADE: Final = "cascade"
_CREATED_AT: Final = "project_created_at"


def project_delete_job(project: Project, *, job_id: str, actor: str, cascade: bool) -> Job:
    """Return the running job that deletes the stored ``project``.

    Args:
        project: The project as it is stored; its creation time tells this row from a
            later one with the same ID.
        job_id: ID of the new job.
        actor: Subject of the caller's token.
        cascade: The job also removes the project's live connections. Otherwise it only
            purges the ones deleted without purge.

    Returns:
        The job to save before anything of the project is removed.
    """
    return Job(
        id=job_id,
        source_id=project.id,
        project_id=project.id,
        job_type=DELETE_PROJECT_JOB,
        tenant_id=project.tenant_id,
        status="running",
        payload={
            "project": project.id,
            "actor": actor,
            _CASCADE: cascade,
            _CREATED_AT: project.created_at.isoformat(),
        },
    )


def is_cascade(job: Job) -> bool:
    """Tell whether a delete job may remove live connections.

    Older releases saved a job for a cascade only and did not mark it.
    """
    return bool(job.payload.get(_CASCADE, True))


def is_deleting(job: Job, project: Project) -> bool:
    """Tell whether ``job`` is running and deletes this very project row.

    A job of an older release does not hold the row's creation time. It counts for a row
    that already existed when the job was queued.
    """
    return (
        job.job_type == DELETE_PROJECT_JOB
        and job.status == "running"
        and (job.tenant_id, job.project_id) == (project.tenant_id, project.id)
        and _was_started_for(job, project.created_at)
    )


def _was_started_for(job: Job, created_at: datetime) -> bool:
    """Tell whether the job's project row is the one created at ``created_at``."""
    recorded = job.payload.get(_CREATED_AT)
    if recorded is None:
        return created_at <= job.enqueued_at
    return datetime.fromisoformat(recorded) == created_at
