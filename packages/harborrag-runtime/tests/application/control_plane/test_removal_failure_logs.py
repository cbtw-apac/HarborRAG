"""A removal that has to wait logs one line; an unexpected error also logs where it came from."""

from __future__ import annotations

import logging

import pytest

from harborrag_core.contracts.errors import (
    HarborAlreadyRunningError,
    HarborInUseError,
    HarborUnavailableError,
)
from harborrag_core.testing.control_plane_fakes import FakeProjectRepository
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_runtime.ingestion.maintenance.connection_removal import (
    ConnectionRemovalIncompleteError,
)
from harborrag_runtime.testing.connection_fakes import fake_control_plane

from .project_delete_fixtures import LIVE_KEY, PausedRemoval, ProjectWorld, project_world

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

EACH_CAUSE = pytest.mark.parametrize(
    ("cause", "logged"),
    [
        pytest.param(HarborInUseError("in use"), (logging.WARNING, False), id="in-use"),
        pytest.param(HarborAlreadyRunningError("runs"), (logging.WARNING, False), id="ingesting"),
        pytest.param(HarborUnavailableError("down"), (logging.WARNING, False), id="store-down"),
        pytest.param(
            ConnectionRemovalIncompleteError("later"), (logging.WARNING, False), id="cleanup-left"
        ),
        pytest.param(KeyError("a bug"), (logging.ERROR, True), id="unexpected"),
    ],
)
"""Each cause with the level it is logged at and whether the record holds a traceback."""


@pytest.fixture
def world() -> ProjectWorld:
    """Return the project and connection services over empty in-memory stores."""
    return project_world(fake_control_plane([], FakeSecrets()))


def _outcome(caplog: pytest.LogCaptureFixture, event: str) -> tuple[int, bool]:
    """Return the level of the one ``event`` record and whether it holds a traceback."""
    (record,) = [record for record in caplog.records if event in record.getMessage()]
    return record.levelno, record.exc_info is not None


@EACH_CAUSE
async def test_a_connection_that_cannot_be_removed_logs_its_cause(
    world: ProjectWorld,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    cause: Exception,
    logged: tuple[int, bool],
) -> None:
    """Kills the mutants that log every cause alike, with a traceback or without one."""
    await world.create("Demo", live=True)

    async def refuse(_: PausedRemoval, **__: object) -> None:
        raise cause

    monkeypatch.setattr(PausedRemoval, "remove", refuse)

    with caplog.at_level(logging.WARNING):
        await world.connections.delete(LIVE_KEY, actor="u")
        await world.connections.aclose()

    assert _outcome(caplog, "control_plane.connection_removal_failed") == logged


@EACH_CAUSE
async def test_a_project_that_cannot_be_removed_logs_its_cause(
    world: ProjectWorld,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    cause: Exception,
    logged: tuple[int, bool],
) -> None:
    """Kills the mutants that log every cause alike, with a traceback or without one."""
    await world.create("Demo", live=True)

    async def refuse(_: FakeProjectRepository, *__: object, **___: object) -> None:
        raise cause

    monkeypatch.setattr(FakeProjectRepository, "delete", refuse)

    with caplog.at_level(logging.WARNING):
        await world.delete(cascade=True)
        await world.connections.aclose()

    assert _outcome(caplog, "control_plane.project_removal_failed") == logged
