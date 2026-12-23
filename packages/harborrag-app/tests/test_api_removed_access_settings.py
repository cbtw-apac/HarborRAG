"""The API refuses to start while a removed shared-tenant access or sign-in variable is set."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import (
    REMOVED_AUTH_VARIABLES,
    ApiSettings,
    reject_removed_auth_settings,
)
from harborrag_core.contracts.errors import HarborConfigurationError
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


@pytest.mark.parametrize("name", ["HARBORRAG_AUTH_MODE", "HARBORRAG_AUTH_SECRET"])
def test_removed_auth_settings_refuse_start(name: str) -> None:
    """Kills the removed setting silently ignored."""
    with pytest.raises(HarborConfigurationError) as raised:
        reject_removed_auth_settings({name: "none"})

    assert name in REMOVED_AUTH_VARIABLES
    assert name in str(raised.value)
    reject_removed_auth_settings({name: ""})


@pytest.mark.parametrize("exported", ["harborrag_auth_secret", "Harborrag_Auth_Secret"])
def test_removed_auth_setting_in_any_case_refuses_start(exported: str) -> None:
    """The refusal names the variable as the documentation spells it, not its value.

    Kills: an exact-case match. 2.0 read the lowercase spelling, so an operator who used it
    would believe signed sessions still work.
    """
    with pytest.raises(HarborConfigurationError, match="HARBORRAG_AUTH_SECRET") as raised:
        reject_removed_auth_settings({exported: LEAKED_VALUE})

    assert LEAKED_VALUE not in str(raised.value)
    reject_removed_auth_settings({exported: "  "})


def test_removed_auth_setting_message_never_holds_its_value() -> None:
    """Kills a refusal that echoes the old signing secret."""
    secret = "sentinel-signing-secret-0123456789abcdef"

    with pytest.raises(HarborConfigurationError) as raised:
        reject_removed_auth_settings({"HARBORRAG_AUTH_SECRET": secret})

    assert secret not in str(raised.value)


def test_mcp_auth_mode_is_not_a_removed_setting() -> None:
    """Kills a refusal that matches the MCP server's own ``HARBORRAG_MCP_AUTH_MODE``."""
    reject_removed_auth_settings({"HARBORRAG_MCP_AUTH_MODE": "api_key"})


def test_app_factory_refuses_a_removed_auth_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kills the factory not calling ``reject_removed_auth_settings``."""
    monkeypatch.setenv("HARBORRAG_AUTH_MODE", "none")

    with pytest.raises(HarborConfigurationError, match="HARBORRAG_AUTH_MODE"):
        create_fastapi_app(ApiSettings())
