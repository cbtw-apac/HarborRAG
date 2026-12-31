"""A project write that meets another one of the same project is a conflict, in memory and SQL.

A caller reads the project first and writes it later, so a create or a delete can come in
between. Every backend runs the same cases.
"""

from __future__ import annotations

import pytest

from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_adapters.repositories.database.control_plane.session import SessionFactory
from harborrag_core.contracts.errors import HarborConflictError, HarborPreconditionFailedError
from harborrag_core.domain.project import Project
from harborrag_core.ports.control_plane import ProjectRepositoryPort
from harborrag_core.testing.control_plane_fakes import FakeProjectRepository

pytestmark = [pytest.mark.contract, pytest.mark.asyncio]


@pytest.fixture(params=["memory", "sql"])
def projects(request: pytest.FixtureRequest, sessions: SessionFactory) -> ProjectRepositoryPort:
    """Return an empty project repository of the backend under test."""
    return FakeProjectRepository() if request.param == "memory" else SqlProjectRepository(sessions)


def _project(name: str, *, tenant_id: str = "acme") -> Project:
    return Project(id="demo", name=name, collection="demo", tenant_id=tenant_id)


@pytest.mark.parametrize("tenant_id", ["acme", "globex"])
async def test_a_second_create_of_a_project_id_changes_nothing(
    projects: ProjectRepositoryPort, tenant_id: str
) -> None:
    """Kills the mutants: the database's own error raised; the second written over the first."""
    await projects.create(_project("First"))

    with pytest.raises(HarborConflictError) as refused:
        await projects.create(_project("Second", tenant_id=tenant_id))

    assert not isinstance(refused.value, HarborPreconditionFailedError)
    stored = await projects.get("demo", tenant_ids=None)
    assert stored is not None
    assert (stored.name, stored.tenant_id, stored.version) == ("First", "acme", 1)


@pytest.mark.parametrize(
    ("expected_version", "is_precondition"), [(None, False), (1, True)], ids=["any", "versioned"]
)
async def test_an_update_of_a_project_deleted_meanwhile_stores_nothing(
    projects: ProjectRepositoryPort, expected_version: int | None, is_precondition: bool
) -> None:
    """Kills the mutants: a ``KeyError`` raised; the deleted project stored again."""
    await projects.create(_project("First"))
    await projects.delete("demo", tenant_ids=None)

    with pytest.raises(HarborConflictError) as refused:
        await projects.update(_project("Second"), expected_version=expected_version)

    assert isinstance(refused.value, HarborPreconditionFailedError) is is_precondition
    assert await projects.get("demo", tenant_ids=None) is None
