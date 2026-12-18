"""An unresolvable ``env:`` reference names its variable in the log and is not retried."""

from __future__ import annotations

import logging

import pytest

from harborrag_core.ingestion import FailureCategory
from harborrag_core.security.secret_refs import SecretRef
from harborrag_runtime.connections.secrets import (
    EnvironmentSecretResolver,
    EnvSecretUnavailableError,
)
from harborrag_runtime.ingestion.failure_classification import ingestion_failure_classifier

_REF = SecretRef.parse("env:CONFLUENCE_TOKEN")
_TOKEN = "ATATT-not-a-real-token"


@pytest.mark.asyncio
async def test_set_variable_resolves() -> None:
    resolver = EnvironmentSecretResolver({"CONFLUENCE_TOKEN": _TOKEN})
    assert await resolver.resolve(_REF, tenant_id="t1") == _TOKEN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environ", "reason"),
    [({}, "unset"), ({"CONFLUENCE_TOKEN": ""}, "empty"), ({"CONFLUENCE_TOKEN": " \r"}, "empty")],
)
async def test_missing_variable_is_logged_by_name_without_value(
    environ: dict[str, str], reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    resolver = EnvironmentSecretResolver(environ)
    with caplog.at_level(logging.WARNING), pytest.raises(EnvSecretUnavailableError, match=reason):
        await resolver.resolve(_REF, tenant_id="t1")
    [record] = [r for r in caplog.records if r.getMessage().startswith("connections.")]
    message = record.getMessage()
    assert "connections.env_secret_unavailable" in message
    assert "env_var=CONFLUENCE_TOKEN" in message
    assert f"reason={reason}" in message
    assert "dropped_fields" not in message


@pytest.mark.asyncio
async def test_a_resolved_value_never_reaches_the_log(caplog: pytest.LogCaptureFixture) -> None:
    resolver = EnvironmentSecretResolver({"CONFLUENCE_TOKEN": _TOKEN})
    with caplog.at_level(logging.DEBUG):
        await resolver.resolve(_REF, tenant_id="t1")
    assert _TOKEN not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pasted",
    ["ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8", "ATATT3xFfGF0abcDEF_123"],
)
async def test_a_token_pasted_as_the_name_is_not_logged(
    pasted: str, caplog: pytest.LogCaptureFixture
) -> None:
    resolver = EnvironmentSecretResolver({})
    with caplog.at_level(logging.WARNING), pytest.raises(EnvSecretUnavailableError):
        await resolver.resolve(SecretRef.parse(f"env:{pasted}"), tenant_id="t1")
    assert pasted not in caplog.text
    assert "env_var=hidden" in caplog.text


def test_env_secret_failure_is_configuration_and_not_retried() -> None:
    failure = ingestion_failure_classifier().classify(
        "DiscoverSourceItems", EnvSecretUnavailableError("environment variable X is not set")
    )
    assert failure.category == FailureCategory.INVALID_CONFIGURATION
    assert failure.retryable is False
    assert failure.code == "env_secret_unavailable"
