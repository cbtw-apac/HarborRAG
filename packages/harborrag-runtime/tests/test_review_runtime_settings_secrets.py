"""Runtime settings keep secrets out of errors and pass store limits and guards through."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from harborrag_runtime.composition.resources import build_graph_config, build_vector_repository
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config.temporal import TemporalRuntimeConfig
from harborrag_runtime.errors import RuntimeConfigurationError

pytestmark = pytest.mark.unit

_SECRET = "Tail-7f3a"
_SECRET_TAIL = _SECRET[-4:]
_PRODUCTION_DB = "postgresql+asyncpg://harbor@db.example.internal/harbor"
_REMOTE_TEMPORAL = "temporal.example.internal:7233"
_OPERATION_TIMEOUT_VARIABLE = "HARBORRAG_FALKORDB_OPERATION_TIMEOUT_SECONDS"


def _production(**overrides: object) -> RuntimeSettings:
    values: dict[str, object] = {"env": "prod", "control_db_url": _PRODUCTION_DB, **overrides}
    return RuntimeSettings(**values)  # type: ignore[arg-type]


def test_failed_model_validator_keeps_secret_values_out_of_the_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model validator's error names the variable but not the secret beside it."""
    monkeypatch.setenv("HARBORRAG_INGESTION_TENANT_ID", "ACME")
    monkeypatch.setenv("HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY", _SECRET)

    with pytest.raises(ValidationError) as caught:
        RuntimeSettings()

    message = str(caught.value)
    assert "HARBORRAG_TENANT_ID" in message
    assert "input_value" not in message
    assert _SECRET_TAIL not in message


def test_failed_after_validator_keeps_secret_values_out_of_the_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An after validator's error explains the refusal but not the secret beside it."""
    monkeypatch.setenv("HARBORRAG_OBJECT_STORE_SECRET_ACCESS_KEY", _SECRET)

    with pytest.raises(ValidationError) as caught:
        RuntimeSettings(env="prod")

    message = str(caught.value)
    assert "SQLite is development-only" in message
    assert "input_value" not in message
    assert _SECRET_TAIL not in message


def test_qdrant_insecure_remote_switch_is_ignored_outside_dev() -> None:
    """Production refuses plain-HTTP remote Qdrant even with the acknowledgement set."""
    settings = _production(
        qdrant_url="http://qdrant.example.internal:6333", qdrant_allow_insecure_remote=True
    )

    with pytest.raises(ValidationError, match="remote Qdrant requires HTTPS"):
        build_vector_repository(settings)


@pytest.mark.parametrize(("env", "allowed"), [("dev", True), ("staging", False), ("prod", False)])
def test_falkordb_insecure_remote_switch_applies_only_in_dev(env: str, *, allowed: bool) -> None:
    """The acknowledgement for remote FalkorDB without SSL counts only in dev."""
    settings = _production(
        env=env, falkordb_host="falkordb.example.internal", falkordb_allow_insecure_remote=True
    )

    if allowed:
        assert build_graph_config(settings).allow_insecure_remote is True
    else:
        with pytest.raises(ValidationError, match="remote FalkorDB requires SSL"):
            build_graph_config(settings)


def test_falkordb_operation_timeout_reaches_the_graph_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARBORRAG_FALKORDB_OPERATION_TIMEOUT_SECONDS`` sets every FalkorDB client's limit.

    The value is each command's socket timeout and the time limit of each graph label
    read, so a large tenant raises it. Unset, it keeps the 30 s default.

    Kills the mutant that leaves the setting out of ``build_graph_config``, so every
    client keeps 30 s whatever the operator sets; and the mutant that drops its positive
    bound, so a 0 passes the settings check and fails only later, when a graph client is
    configured.
    """
    monkeypatch.delenv(_OPERATION_TIMEOUT_VARIABLE, raising=False)
    assert build_graph_config(RuntimeSettings()).operation_timeout_seconds == 30.0

    monkeypatch.setenv(_OPERATION_TIMEOUT_VARIABLE, "120")
    assert build_graph_config(RuntimeSettings()).operation_timeout_seconds == 120.0

    monkeypatch.setenv(_OPERATION_TIMEOUT_VARIABLE, "0")
    with pytest.raises(ValidationError, match="greater than 0"):
        RuntimeSettings()


def _temporal_file(
    tmp_path: Path, *, allow_insecure_remote: bool, target: str = _REMOTE_TEMPORAL
) -> Path:
    path = tmp_path / "temporal.yaml"
    path.write_text(
        "version: 1\n"
        "connection:\n"
        f"  target: {target}\n"
        f"  allow_insecure_remote: {str(allow_insecure_remote).lower()}\n",
        encoding="utf-8",
    )
    return path


def test_temporal_insecure_remote_switch_from_the_environment_is_ignored_outside_dev(
    tmp_path: Path,
) -> None:
    """Production refuses remote Temporal without TLS when the variable acknowledges it."""
    settings = _production(
        temporal_config_path=_temporal_file(
            tmp_path, allow_insecure_remote=False, target="localhost:7233"
        ),
        temporal_target=_REMOTE_TEMPORAL,
        temporal_allow_insecure_remote=True,
    )

    with pytest.raises(RuntimeConfigurationError, match="remote Temporal requires TLS"):
        TemporalRuntimeConfig.from_settings(settings)


def test_temporal_insecure_remote_switch_from_the_file_is_ignored_outside_dev(
    tmp_path: Path,
) -> None:
    """Production refuses remote Temporal without TLS when the file acknowledges it."""
    settings = _production(
        temporal_config_path=_temporal_file(tmp_path, allow_insecure_remote=True)
    )

    with pytest.raises(RuntimeConfigurationError, match="remote Temporal requires TLS"):
        TemporalRuntimeConfig.from_settings(settings)


def test_temporal_insecure_remote_switch_still_applies_in_dev(tmp_path: Path) -> None:
    """In dev the file's acknowledgement reaches the Temporal connection config."""
    settings = RuntimeSettings(
        env="dev",
        temporal_config_path=_temporal_file(tmp_path, allow_insecure_remote=True),
    )

    config = TemporalRuntimeConfig.from_settings(settings)

    assert config.connection.allow_insecure_remote is True
