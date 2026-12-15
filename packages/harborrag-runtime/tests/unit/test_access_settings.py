"""Runtime access settings: defaults, bounds and the hidden database URL."""

from __future__ import annotations

import os

import pytest
from pydantic import ValidationError

from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = [pytest.mark.unit, pytest.mark.acl]

POSTGRES_CONTROL_DSN = "postgresql+asyncpg://owner:control-secret@db.internal:5432/harborrag"
ACCESS_DSN = "postgresql+asyncpg://harborrag_search:access-secret@db.internal:5432/harborrag"


@pytest.fixture(autouse=True)
def _no_ambient_harborrag_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Decide each case from its arguments, never from an exported HARBORRAG_ variable."""
    for name in [key for key in os.environ if key.startswith("HARBORRAG_")]:
        monkeypatch.delenv(name, raising=False)


def test_access_settings_defaults() -> None:
    """Access settings default to no database, a 2 second timeout and a 60 second cache."""
    settings = RuntimeSettings()

    assert settings.access_db_url is None
    assert settings.access_lookup_timeout_seconds == 2.0
    assert settings.access_cache_ttl_seconds == 60


def test_access_cache_ttl_above_60_rejected() -> None:
    """Mutant killed: the cache bound raised past the 60-second revocation limit."""
    assert RuntimeSettings(access_cache_ttl_seconds=60).access_cache_ttl_seconds == 60
    with pytest.raises(ValidationError, match="access_cache_ttl_seconds"):
        RuntimeSettings(access_cache_ttl_seconds=61)


@pytest.mark.parametrize("seconds", [0, -1.0])
def test_access_lookup_timeout_must_be_positive(seconds: float) -> None:
    """Mutant killed: a zero or negative lookup deadline accepted."""
    with pytest.raises(ValidationError, match="access_lookup_timeout_seconds"):
        RuntimeSettings(access_lookup_timeout_seconds=seconds)


def test_access_db_url_read_from_environment_and_hidden_in_repr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutant killed: ``access_db_url`` typed ``str``, so its password shows in a repr."""
    monkeypatch.setenv("HARBORRAG_ACCESS_DB_URL", ACCESS_DSN)

    settings = RuntimeSettings()

    assert settings.access_db_url is not None
    assert settings.access_db_url.get_secret_value() == ACCESS_DSN
    assert "access-secret" not in repr(settings)


def test_production_settings_without_access_db_url_still_construct() -> None:
    """Mutant killed: the access login requirement moved into the settings validator."""
    settings = RuntimeSettings(
        env="prod", control_db_url=POSTGRES_CONTROL_DSN, secrets_encryption_key="k" * 32
    )

    assert settings.access_db_url is None
