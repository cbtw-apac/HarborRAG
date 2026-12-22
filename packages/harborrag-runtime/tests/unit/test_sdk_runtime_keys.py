"""The SDK config file rejects keys under ``runtime:`` that are not runtime settings."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from harborrag_runtime.sdk import HarborRAGConfig

pytestmark = pytest.mark.unit

LEAKED_VALUE = "leak-7f3a"
SYNTHETIC_PASSWORD = "pw-7f3a"


def _write(tmp_path: Path, runtime: str) -> Path:
    path = tmp_path / "sdk.yaml"
    path.write_text(f"runtime:\n{runtime}", encoding="utf-8")
    return path


def test_sdk_config_misspelled_runtime_keys_are_named(tmp_path: Path) -> None:
    """Every misspelled key is named in one error, in sorted order."""
    path = _write(
        tmp_path,
        "  contol_db_url: postgresql+asyncpg://demo@database.invalid/control\n  tennant_id: DEMO\n",
    )

    with pytest.raises(ValueError, match="contol_db_url, tennant_id"):
        HarborRAGConfig.from_file(path)


def test_sdk_config_uppercase_runtime_key_is_unknown(tmp_path: Path) -> None:
    """A key is a settings field name, so its environment spelling is unknown."""
    with pytest.raises(ValueError, match="TENANT_ID"):
        HarborRAGConfig.from_file(_write(tmp_path, "  TENANT_ID: DEMO\n"))


def test_sdk_config_known_runtime_keys_load(tmp_path: Path) -> None:
    """Known keys reach the runtime settings with their values."""
    config = HarborRAGConfig.from_file(
        _write(tmp_path, "  tenant_id: DEMO\n  control_db_pool_size: 30\n")
    )

    assert (config.runtime.tenant_id, config.runtime.control_db_pool_size) == ("DEMO", 30)


def test_sdk_config_removed_memory_keys_are_unknown(tmp_path: Path) -> None:
    """A memory key that an earlier release read is refused as unknown."""
    with pytest.raises(ValueError, match="memory_retention_days_user"):
        HarborRAGConfig.from_file(_write(tmp_path, "  memory_retention_days_user: 30\n"))


@pytest.mark.acl
@pytest.mark.parametrize(
    ("key", "name"),
    [
        ("corpus_access_mode", "HARBORRAG_CORPUS_ACCESS_MODE"),
        ("corpus_shared_tenant_id", "HARBORRAG_CORPUS_SHARED_TENANT_ID"),
    ],
)
def test_sdk_config_removed_access_key_is_refused_like_its_variable(
    tmp_path: Path, key: str, name: str
) -> None:
    """A removed access key is refused with the message its environment variable gets.

    Kills: the unknown-key check answering first, with another message; a loader that
    drops the key before the settings see it.
    """
    with pytest.raises(ValueError, match="removed in 2.1.0") as raised:
        HarborRAGConfig.from_file(_write(tmp_path, f"  {key}: {LEAKED_VALUE}\n"))

    assert str(raised.value) == (
        f"{name} was removed in 2.1.0; tenant access now comes only from group grants. "
        "Unset it; see 'Remove the shared-tenant settings' in the 2.1.0 upgrade guide"
    )


@pytest.mark.acl
def test_sdk_config_blank_removed_access_key_is_still_refused(tmp_path: Path) -> None:
    """A removed access key without a value is refused as an unknown key, never dropped.

    Kills: a removed key let past the unknown-key check whatever its value, which the
    settings then drop when it is blank.
    """
    with pytest.raises(ValueError, match="fields: corpus_access_mode$"):
        HarborRAGConfig.from_file(_write(tmp_path, '  corpus_access_mode: ""\n'))


@pytest.mark.acl
@pytest.mark.parametrize(
    "runtime",
    [
        pytest.param(
            {
                "corpus_access_mode": "tenant_shared",
                "control_db_url": f"postgresql+asyncpg://reader:{SYNTHETIC_PASSWORD}@db/harbor",
            },
            id="removed-access-setting",
        ),
        pytest.param(
            {"env": "prod", "control_db_url": f"sqlite+aiosqlite:///./{SYNTHETIC_PASSWORD}.db"},
            id="sqlite-outside-dev",
        ),
    ],
)
def test_sdk_config_refusal_never_echoes_a_secret(runtime: dict[str, str]) -> None:
    """A refused SDK configuration names the problem without echoing any runtime value.

    The control-database URL holds a synthetic password, and it appears in neither the
    error's text nor its ``repr``. The password is short, so pydantic's shortening of a
    long input cannot hide it by chance.

    Kills: ``hide_input_in_errors`` missing from ``HarborRAGConfig``, which prints the
    ``runtime`` mapping, secrets included, in every refusal it wraps.
    """
    with pytest.raises(ValidationError) as raised:
        HarborRAGConfig(runtime=runtime)

    shown = f"{raised.value}\n{raised.value!r}"
    assert "HARBORRAG_" in shown
    assert SYNTHETIC_PASSWORD not in shown
