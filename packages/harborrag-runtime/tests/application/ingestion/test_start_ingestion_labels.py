"""An HTTP start resolves the connection's labels before it registers the run."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio
from runtime_ingestion.connection_support import connection_row, project_row
from runtime_ingestion.fixtures.release import build_control_plane

from harborrag_core.contracts.errors import MappingGap, SourceMappingError
from harborrag_core.domain.project import Project
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_engine.ingestion.models import IngestionCreateCommand
from harborrag_runtime.application.ingestion.connection_sources import ConnectionSourceInputBuilder
from harborrag_runtime.application.ingestion.service import IngestionApplicationService
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.execution.source_submission import prepare_source_submission
from harborrag_runtime.execution.task_registry import IngestionTaskRegistry
from harborrag_runtime.ingestion.connections import ConnectionNotFoundError
from harborrag_runtime.testing.connection_fakes import fake_control_plane

from ..application_fixtures import FakeTemporalClient

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "tenant-1"
OTHER_TENANT = "tenant-2"
OTHER_PROJECT = "other-project"
SOURCE_KEY = "docs"


@dataclass(frozen=True, slots=True)
class _Start:
    """An ingestion service over fake connections, a SQLite task store and a fake client.

    Attributes:
        service: The service under test.
        plane: Control-plane repositories holding the projects and connections.
        registry: Durable task store the service registers runs in.
        temporal: Client that records every started run.
    """

    service: IngestionApplicationService
    plane: ControlPlaneRepositories
    registry: IngestionTaskRegistry
    temporal: FakeTemporalClient

    async def submit(self) -> dict[str, object]:
        """Start an ingestion of ``SOURCE_KEY`` for ``TENANT``."""
        return await self.service.submit(
            IngestionCreateCommand(
                tenant_id=TENANT,
                connection_id=SOURCE_KEY,
                force_reprocess=False,
                public_request={"connection_id": SOURCE_KEY},
            ),
            idempotency_key=None,
        )

    async def task_count(self) -> int:
        """Return how many runs the task store holds."""
        return len((await self.registry.list_tasks(limit=100)).items)

    async def store_connection(
        self, *, tenant_id: str = TENANT, project_id: str = "default"
    ) -> str:
        """Store a local connection under ``SOURCE_KEY`` and return its ``sources.id``."""
        stored, _ = await self.plane.connections.put(
            connection_row(
                "local",
                tenant_id=tenant_id,
                project_id=project_id,
                config={"source_path": "/data/sources"},
            )
        )
        return stored.id


def _settings(tmp_path: Path) -> RuntimeSettings:
    """Return settings with a minimal parser catalog and no ``connectors.yaml``."""
    parsers = tmp_path / "parsers.yaml"
    parsers.write_text("version: 1\nparsers: {}\n", encoding="utf-8")
    return RuntimeSettings(
        tenant_id=TENANT,
        parser_config_path=parsers,
        connector_config_path=tmp_path / "connectors.yaml",
    )


async def _start(tmp_path: Path, projects: list[Project]) -> AsyncIterator[_Start]:
    """Yield a start over ``projects`` whose task store is closed afterwards."""
    plane = fake_control_plane(projects, FakeSecrets())
    temporal = FakeTemporalClient()
    async with build_control_plane(tmp_path) as control:
        registry = IngestionTaskRegistry(control)

        async def client() -> FakeTemporalClient:
            return temporal

        async def store() -> IngestionTaskRegistry:
            return registry

        service = IngestionApplicationService(
            _settings(tmp_path),
            client_provider=client,
            task_store_provider=store,
            source_input_builder=ConnectionSourceInputBuilder(
                lambda: plane, prepare=prepare_source_submission
            ),
            task_id_factory=lambda: "run-1",
        )
        yield _Start(service, plane, registry, temporal)


@pytest_asyncio.fixture
async def start(tmp_path: Path) -> AsyncIterator[_Start]:
    """A start where each tenant holds one project of its own."""
    projects = [
        project_row(tenant_id=TENANT),
        project_row(tenant_id=OTHER_TENANT, project_id=OTHER_PROJECT),
    ]
    async for value in _start(tmp_path, projects):
        yield value


@pytest_asyncio.fixture
async def unmapped_start(tmp_path: Path) -> AsyncIterator[_Start]:
    """A start where the ``default`` project belongs to the other tenant."""
    async for value in _start(tmp_path, [project_row(tenant_id=OTHER_TENANT)]):
        yield value


@pytest.mark.asyncio
async def test_start_registers_the_run_with_its_labels(start: _Start) -> None:
    """The registered task row and the started run both carry the connection's labels.

    Mutant killed: ``prepare_source_submission`` building the submission with
    ``labels=None``, which registers and starts an unlabelled run.
    """
    source_id = await start.store_connection()

    await start.submit()

    task = await start.registry.get("run-1")
    assert task is not None
    assert task.request["labels"] == {
        "tenant_id": TENANT,
        "project_id": "default",
        "source_id": source_id,
    }
    assert [run.labels for run in start.temporal.started] == [
        SourceLabels(TENANT, "default", source_id)
    ]


@pytest.mark.asyncio
async def test_start_with_invalid_mapping_registers_no_task_and_answers_source_mapping_invalid(
    unmapped_start: _Start,
) -> None:
    """A connection whose project sits in another tenant is refused before any task row.

    Mutant killed: the label check dropped from ``resolve_connection``, which registers
    and starts a run for a connection that maps to no project of its tenant.
    """
    await unmapped_start.store_connection()

    with pytest.raises(SourceMappingError) as raised:
        await unmapped_start.submit()

    assert raised.value.error_code == "source_mapping_invalid"
    assert raised.value.gap is MappingGap.PROJECT_IN_OTHER_TENANT
    assert await unmapped_start.task_count() == 0
    assert unmapped_start.temporal.started == []


@pytest.mark.asyncio
async def test_start_for_a_deleted_connection_registers_no_task(start: _Start) -> None:
    """A connection deleted without purge keeps its row but answers not found.

    Mutant killed: the submission's lookup keeps deleted rows. The retired-status guard
    in ``labels_for`` then refuses with ``source_mapping_invalid`` instead of not found;
    with the guard gone too, a task row is written.
    """
    await start.store_connection()
    await start.plane.connections.set_status(
        tenant_id=TENANT, source_key=SOURCE_KEY, status="deleted"
    )

    with pytest.raises(ConnectionNotFoundError):
        await start.submit()

    assert await start.task_count() == 0
    assert start.temporal.started == []


@pytest.mark.asyncio
async def test_start_for_another_tenants_connection_registers_no_task(start: _Start) -> None:
    """A source key that only another tenant holds answers not found for this tenant.

    Mutant killed: the connection looked up without the submission's tenant, together
    with the tenant check in ``ConnectionResolver.resolve`` removed. The tenant check in
    ``PreparedSourceSubmission`` then refuses with ``ValueError`` instead of not found;
    with that check gone too, a task row is written with the other tenant's labels.
    """
    await start.store_connection(tenant_id=OTHER_TENANT, project_id=OTHER_PROJECT)

    with pytest.raises(ConnectionNotFoundError):
        await start.submit()

    assert await start.task_count() == 0
    assert start.temporal.started == []
