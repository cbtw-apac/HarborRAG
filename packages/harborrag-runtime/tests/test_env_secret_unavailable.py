"""Secret resolution, worker diagnostics and ingestion retry policy."""

from __future__ import annotations

import logging

import pytest
from sqlalchemy.exc import TimeoutError as ConnectionPoolTimeoutError

from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_core.domain.connection_snapshot import ConnectionSnapshot
from harborrag_core.domain.project import Project
from harborrag_core.ingestion import FailureCategory
from harborrag_core.security.secret_refs import SecretRef
from harborrag_core.testing.control_plane_fakes import FakeConnectionRevisionRepository
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_runtime.application.control_plane.connection_models import ConnectionWrite
from harborrag_runtime.connections.secrets import (
    EnvironmentSecretResolver,
    EnvSecretUnavailableError,
    SecretUnavailableError,
    default_secret_resolver,
)
from harborrag_runtime.ingestion.connections import ConnectorPool
from harborrag_runtime.ingestion.failure_classification import ingestion_failure_classifier
from harborrag_runtime.testing.connection_fakes import CONNECTION_KEY, JIRA_WRITE, connection_world

pytestmark = pytest.mark.unit

_EVENT = "connections.env_secret_unavailable"


async def _worker_failure(name: str, environ: dict[str, str]) -> EnvSecretUnavailableError:
    """Resolve a saved reference through the worker's connector pool."""
    snapshot = ConnectionSnapshot(
        tenant_id="acme",
        source_key="wiki",
        source_type="confluence",
        credentials={"api_token": {"secret_ref": f"env:{name}"}},
    )
    revisions = FakeConnectionRevisionRepository()
    await revisions.save(snapshot)
    pool = ConnectorPool(
        revisions=revisions,
        secrets=default_secret_resolver(FakeSecrets(), environ=environ),
        destination_policy=DestinationPolicy(),
    )
    with pytest.raises(EnvSecretUnavailableError) as caught:
        await pool.connector(
            tenant_id=snapshot.tenant_id,
            task_id="run",
            configuration_fingerprint=snapshot.fingerprint,
        )
    return caught.value


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["CONFLUENCE_TOKEN", "custom_worker_token"])
async def test_resolved_values_remain_intact_and_private(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Allow custom names and preserve meaningful whitespace in nonblank secrets."""
    value = " synthetic-token "
    resolver = EnvironmentSecretResolver({name: value})
    with caplog.at_level(logging.DEBUG):
        assert await resolver.resolve(SecretRef.parse(f"env:{name}"), tenant_id="acme") == value
    assert "synthetic-token" not in caplog.text
    assert _EVENT not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environ", "reason"),
    [({}, "unset"), ({"CONFLUENCE_TOKEN": ""}, "empty"), ({"CONFLUENCE_TOKEN": " \r"}, "empty")],
)
async def test_worker_reports_a_known_connector_variable(
    environ: dict[str, str], reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Emit one actionable warning with the same fields in both log representations."""
    with caplog.at_level(logging.WARNING):
        error = await _worker_failure("CONFLUENCE_TOKEN", environ)
    assert reason in str(error)
    [record] = [r for r in caplog.records if getattr(r, "event", None) == _EVENT]
    assert record.levelno == logging.WARNING
    assert record.__dict__["env_var"] == "CONFLUENCE_TOKEN"
    assert record.__dict__["reason"] == reason
    assert "env_var=CONFLUENCE_TOKEN" in record.getMessage()
    assert f"reason={reason}" in record.getMessage()
    assert "dropped_fields" not in record.getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
        "ATATT3xFfGF0abcDEF_123",
        "ABCD0123456789ABCDEF0123456789AB",
        "CUSTOM_WORKER_TOKEN",
        "JIRA_TOKEN_EXTRA",
    ],
)
async def test_unapproved_reference_stays_out_of_logs_and_errors(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Hide arbitrary input even when it resembles a conventional variable name."""
    with caplog.at_level(logging.DEBUG):
        error = await _worker_failure(name, {})
    assert name not in caplog.text
    assert name not in str(error)
    assert name not in repr(vars(error))
    [record] = [r for r in caplog.records if getattr(r, "event", None) == _EVENT]
    assert record.__dict__["env_var"] == "hidden"
    assert "env_var=hidden" in record.getMessage()


@pytest.mark.asyncio
async def test_api_check_of_saved_reference_does_not_diagnose_the_worker(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test an operator-created connection from the API without the worker's variable."""
    monkeypatch.delenv("JIRA_TOKEN", raising=False)
    world = connection_world([Project(id="demo", name="Demo", collection="demo", tenant_id="acme")])
    write = ConnectionWrite(
        "jira", {**JIRA_WRITE.credentials, "api_token": {"secret_ref": "env:JIRA_TOKEN"}}, {}
    )
    await world.service.put(CONNECTION_KEY, write, actor="ops", origin="operator")
    with caplog.at_level(logging.DEBUG):
        report = await world.service.test(CONNECTION_KEY, None)
    assert report["ok"] is False
    assert report["error_category"] == "secret_unavailable"
    assert _EVENT not in caplog.text
    assert "JIRA_TOKEN" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference", "code"),
    [
        ("env:CONFLUENCE_TOKEN", "env_secret_unavailable"),
        ("secret://missing", "secret_unavailable"),
        ("vault:kv/missing", "secret_unavailable"),
    ],
)
async def test_missing_secret_is_a_permanent_configuration_error(reference: str, code: str) -> None:
    """Preserve the more specific environment error ahead of its parent class."""
    resolver = default_secret_resolver(FakeSecrets(), environ={})
    with pytest.raises(SecretUnavailableError) as caught:
        await resolver.resolve_credentials({"token": {"secret_ref": reference}}, tenant_id="acme")
    failure = ingestion_failure_classifier().classify("DiscoverSourceItems", caught.value)
    assert failure.category == FailureCategory.INVALID_CONFIGURATION
    assert failure.retryable is False
    assert failure.code == code


def test_storage_timeout_remains_retryable() -> None:
    """Keep infrastructure failures eligible for a later discovery attempt."""
    failure = ingestion_failure_classifier().classify(
        "DiscoverSourceItems", ConnectionPoolTimeoutError()
    )
    assert failure.category == FailureCategory.TRANSIENT
    assert failure.retryable is True
