"""The API refuses to start while a removed shared-tenant access variable is set."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_runtime.application.composition import selection
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = [pytest.mark.unit, pytest.mark.acl]

LEAKED_VALUE = "leak-7f3a"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["HARBORRAG_CORPUS_ACCESS_MODE", "HARBORRAG_CORPUS_SHARED_TENANT_ID"]
)
async def test_api_start_fails_naming_the_removed_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    """The lifespan refuses the variable before it composes a service or opens a database.

    The error names the variable, not its value.

    Kills: an API process that builds its own settings object without the guard; a refusal
    that comes after the app service was composed and its database migrated.
    """
    composed: list[RuntimeSettings] = []
    compose = selection._app_service_from

    def recording_compose(settings: RuntimeSettings) -> object:
        """Record a composition, then compose as the real function does."""
        composed.append(settings)
        return compose(settings)

    monkeypatch.setattr(selection, "_app_service_from", recording_compose)
    monkeypatch.setenv(name, LEAKED_VALUE)
    app = create_fastapi_app(ApiSettings())

    with pytest.raises(ValidationError) as raised:
        async with app.router.lifespan_context(app):
            pytest.fail("the API started with a removed access setting")

    assert name in str(raised.value)
    assert LEAKED_VALUE not in str(raised.value)
    assert composed == []
    assert list(tmp_path.rglob("*.db")) == []
