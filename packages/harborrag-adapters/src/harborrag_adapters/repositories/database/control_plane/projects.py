"""SQLAlchemy control-plane repositories grouped by capability."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from harborrag_adapters.repositories.database.control_plane.schemas import (
    ProjectRow,
)
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborInUseError,
    HarborPreconditionFailedError,
)
from harborrag_core.domain.project import Project

from .mapping import project_to_domain, utc_now
from .session import SessionFactory

logger = logging.getLogger("harborrag.adapters.control_plane.projects")


@dataclass(slots=True)
class SqlProjectRepository:
    """ProjectRepositoryPort over the projects table."""

    sessions: SessionFactory

    async def list(self, *, tenant_ids: frozenset[str] | None) -> list[Project]:
        """Projects visible to ``tenant_ids`` (None: unrestricted), by creation time.

        A row that fails project validation, such as one in tenant ``*``, is logged and
        left out, so one stale row never hides every other tenant's projects.
        """
        statement = sa.select(ProjectRow).order_by(ProjectRow.created_at)
        if tenant_ids is not None:
            statement = statement.where(ProjectRow.tenant_id.in_(tenant_ids))
        async with self.sessions() as session:
            rows = await session.scalars(statement)
            return [project for row in rows if (project := _listed(row)) is not None]

    async def has_any(self) -> bool:
        """Whether the table holds a row in any tenant, one that ``list`` skips included."""
        async with self.sessions() as session:
            return await session.scalar(sa.select(ProjectRow.id).limit(1)) is not None

    async def get(self, project_id: str, *, tenant_ids: frozenset[str] | None) -> Project | None:
        """One project by id within ``tenant_ids``, or None."""
        async with self.sessions() as session:
            row = await session.get(ProjectRow, project_id)
            if row is None or (tenant_ids is not None and row.tenant_id not in tenant_ids):
                return None
            return project_to_domain(row)

    async def create(self, project: Project) -> Project:
        """Insert a new projects row from the aggregate.

        Args:
            project: The project to store.

        Returns:
            The project at version 1.

        Raises:
            HarborConflictError: A row of any tenant already has this ID.
        """
        row = ProjectRow(
            id=project.id,
            tenant_id=project.tenant_id,
            name=project.name,
            description=project.description,
            collection=project.collection,
            status=project.status,
            created_at=project.created_at,
            updated_at=project.updated_at,
            documents=project.stats.documents,
            chunks=project.stats.chunks,
            size_bytes=project.stats.size_bytes,
            last_sync_at=project.stats.last_sync_at,
            version=1,
        )
        try:
            async with self.sessions.begin() as session:
                session.add(row)
        except IntegrityError as error:
            raise HarborConflictError(f"project {project.id!r} already exists") from error
        return replace(project, version=1)

    async def update(self, project: Project, *, expected_version: int | None = None) -> Project:
        """Overwrite the mutable fields of an existing project and advance its version.

        Args:
            project: The project with its changes.
            expected_version: Fail unless the stored version equals this value.

        Returns:
            The stored project with its new version.

        Raises:
            HarborConflictError: The project belongs to another tenant, or it is gone.
            HarborPreconditionFailedError: ``expected_version`` is not the stored version, or
                the project is gone.
        """
        async with self.sessions.begin() as session:
            row = await session.get(ProjectRow, project.id, with_for_update=True)
            if row is None:
                if expected_version is not None:
                    raise HarborPreconditionFailedError("project does not exist")
                raise HarborConflictError(f"project {project.id!r} no longer exists")
            if row.tenant_id != project.tenant_id:
                raise HarborConflictError("project tenant identity is immutable")
            if expected_version is not None and expected_version != row.version:
                raise HarborPreconditionFailedError("project version does not match")
            row.version += 1
            row.name = project.name
            row.description = project.description
            row.collection = project.collection
            row.status = project.status
            row.updated_at = utc_now()
            row.documents = project.stats.documents
            row.chunks = project.stats.chunks
            row.size_bytes = project.stats.size_bytes
            row.last_sync_at = project.stats.last_sync_at
            stored = project_to_domain(row)
        return stored

    async def delete(self, project_id: str, *, tenant_ids: frozenset[str] | None) -> None:
        """Delete the project row within ``tenant_ids`` (index tombstones are the engine's job).

        Args:
            project_id: Project to delete.
            tenant_ids: Allowed tenant scope; ``None`` is unrestricted.

        Raises:
            HarborInUseError: A connection or an access grant still references the
                project, for example one created after the caller checked.
        """
        statement = sa.delete(ProjectRow).where(ProjectRow.id == project_id)
        if tenant_ids is not None:
            statement = statement.where(ProjectRow.tenant_id.in_(tenant_ids))
        try:
            async with self.sessions.begin() as session:
                await session.execute(statement)
        except IntegrityError as error:
            raise HarborInUseError(
                "a connection or an access grant still references the project"
            ) from error


def _listed(row: ProjectRow) -> Project | None:
    """Map a listed row; log and skip one that fails project validation.

    The warning names the table and the row ID only, never the row's content.

    Args:
        row: The stored row.

    Returns:
        The project, or ``None`` when the row fails validation.
    """
    try:
        return project_to_domain(row)
    except (TypeError, ValueError) as error:
        logger.warning(
            "Skipping a project row that fails validation table=projects row_id=%s error_type=%s",
            row.id,
            type(error).__name__,
        )
        return None
