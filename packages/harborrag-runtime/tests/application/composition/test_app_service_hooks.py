"""The app service's hooks for the API's start-up, background loops and shutdown."""

from __future__ import annotations

import pytest

from harborrag_runtime.application import AppResponse, BaseAppService
from harborrag_runtime.application.composition.service import AppService
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = pytest.mark.unit


class _SmallestService(BaseAppService):
    """An app service with only the members that every one must have."""

    @property
    def runtime_settings(self) -> RuntimeSettings:
        """The settings of the test's environment."""
        return RuntimeSettings()

    def health(self) -> AppResponse:
        """Report a ready service."""
        return AppResponse(ok=True, data={})


@pytest.mark.asyncio
async def test_a_service_without_background_work_answers_every_hook_with_nothing_done() -> None:
    """The API calls each hook, so a custom service written without one must still start.

    Kills the mutants: a hook without a default, which stops that start-up; and an empty
    freshness report, which would claim that the sources were read and that there are none.
    """
    service = _SmallestService()

    await service.start_config_provider()
    await service.run_schedule_slots()
    await service.aclose()

    assert await service.import_connectors_once() == 0
    assert await service.resume_connection_removals() == 0
    assert await service.seed_settings_once() is None
    assert await service.sync_declared_schedules() is None
    assert await service.source_freshness(limit=1) is None


@pytest.mark.parametrize(
    "hook",
    [
        "aclose",
        "import_connectors_once",
        "lend_access",
        "recover_pending_control_plane_effects",
        "recover_pending_submissions",
        "resume_connection_removals",
        "run_schedule_slots",
        "seed_settings_once",
        "source_freshness",
        "start_config_provider",
        "sync_declared_schedules",
        "sync_ingestion_progress",
    ],
)
def test_the_composed_service_has_its_own_version_of_every_hook(hook: str) -> None:
    """A hook that only the base class answers does nothing, and nobody would see it.

    Kills the mutant that drops or renames one of them: schedules, removals or recovery then
    stop without an error.
    """
    assert getattr(AppService, hook) is not getattr(BaseAppService, hook)
