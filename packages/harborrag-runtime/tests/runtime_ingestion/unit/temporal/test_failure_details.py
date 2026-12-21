"""Disclosure rules for Temporal failures and previously stored task summaries."""

from __future__ import annotations

import pytest
from temporalio.api.failure.v1 import Failure
from temporalio.converter import DefaultFailureConverter, DefaultPayloadConverter
from temporalio.exceptions import ApplicationError

from harborrag_adapters.connectors.policies.network import (
    BlockedDestinationError,
    DestinationPolicy,
)
from harborrag_adapters.connectors.sharepoint.skips import SharePointItemUnavailableError
from harborrag_core.ingestion import IngestionTask, IngestionTaskState
from harborrag_engine.control_plane.connection_views import ingestion_view
from harborrag_runtime.ingestion.connection_checks import classify
from harborrag_runtime.ingestion.failure_classification import ingestion_failure_classifier
from harborrag_runtime.ingestion.observability import IngestionTelemetry
from harborrag_runtime.temporal.activity_observability import ActivityObservability
from harborrag_runtime.temporal.failure_handling import durable_safe_detail, durable_skip_reason
from harborrag_runtime.temporal.schemas import SourceFailureInput

pytestmark = pytest.mark.unit

_GUIDANCE = (
    "wiki.internal resolves to the private address 10.0.0.5; list the host or its network "
    "in HARBORRAG_CONNECTOR_ALLOWED_HOSTS to allow it"
)


def _round_trip(error: Exception) -> ApplicationError:
    """Serialize the actual boundary exception using Temporal's failure converter."""
    with pytest.raises(ApplicationError) as caught:
        with ActivityObservability(IngestionTelemetry()).boundary("DiscoverSourceItems"):
            raise error
    converter = DefaultFailureConverter()
    payloads = DefaultPayloadConverter()
    encoded = Failure()
    converter.to_failure(caught.value, payloads, encoded)
    restored = converter.from_failure(encoded, payloads)
    assert isinstance(restored, ApplicationError)
    return restored


def test_only_policy_guidance_survives_a_change_in_diagnostic_text() -> None:
    """A diagnostic change must leave the connection test and ingestion guidance intact."""
    with pytest.raises(BlockedDestinationError) as caught:
        DestinationPolicy().check("wiki.internal", "10.0.0.5")
    error = caught.value
    error.args = ("synthetic-private",)
    classified = ingestion_failure_classifier().classify("DiscoverSourceItems", error)
    assert classified.detail == _GUIDANCE
    assert classify(error, default="reachable")[2] == _GUIDANCE
    restored = _round_trip(error)
    assert restored.type == "destination_blocked"
    assert restored.non_retryable
    assert durable_safe_detail(restored) == _GUIDANCE
    assert durable_skip_reason(restored) is None
    assert "synthetic-private" not in str(restored.details)


def test_unapproved_error_cannot_opt_itself_into_history() -> None:
    """A coincidental attribute on an unknown exception must stay private."""

    class VendorError(Exception):
        """An unrelated exception with its own disclosure convention."""

        safe_detail = "synthetic-private"

    for error in (VendorError(), BlockedDestinationError("synthetic-private")):
        assert ingestion_failure_classifier().classify("DiscoverSourceItems", error).detail is None
        assert not _round_trip(error).details


@pytest.mark.parametrize(
    ("host", "address", "expected_host"),
    [
        ("fe80::1%interface", "fe80::1%interface", "fe80::1"),
        ("https://user:pass@host/path", "10.0.0.5", "10.0.0.5"),
        ("wiki.internal.", "fd00::1", "wiki.internal."),
    ],
)
def test_guidance_contains_only_the_hostname_and_address(
    host: str, address: str, expected_host: str
) -> None:
    """Exclude interface names and URL components even for malformed input."""
    with pytest.raises(BlockedDestinationError) as caught:
        DestinationPolicy().check(host, address)
    expected = f"{expected_host} resolves to the private address {address.partition('%')[0]};"
    detail = durable_safe_detail(_round_trip(caught.value))
    assert detail is not None and detail.startswith(expected)


def test_skip_reason_remains_a_single_payload() -> None:
    """Keep the original one-string skip format readable by older workers."""
    restored = _round_trip(SharePointItemUnavailableError("throttled", status_code=429))
    assert tuple(restored.details) == ("TRANSIENT_ERROR_MAX_RETRIES",)
    assert durable_skip_reason(restored) == "TRANSIENT_ERROR_MAX_RETRIES"
    assert durable_safe_detail(restored) is None


@pytest.mark.parametrize(
    ("code", "detail"),
    [
        ("source_unavailable", _GUIDANCE),
        ("destination_blocked", "synthetic-private"),
        ("destination_blocked", "https://user:pass@" + _GUIDANCE),
        ("destination_blocked", _GUIDANCE + "?signature=private"),
        ("destination_blocked", _GUIDANCE.replace("10.0.0.5", "not-an-ip")),
        ("destination_blocked", {"message": _GUIDANCE}),
    ],
)
def test_unapproved_details_are_hidden_in_history_reads_and_stored_runs(
    code: str, detail: object
) -> None:
    """Reject unexpected data even when a prior worker already persisted it."""
    assert durable_safe_detail(ApplicationError("failed", "", detail, type=code)) is None
    tagged = ApplicationError("failed", {"harborrag.safe_detail.v1": detail}, type=code)
    assert durable_safe_detail(tagged) is None
    task = IngestionTask(
        task_id="failed",
        source_scope_id="docs",
        status=IngestionTaskState.FAILED,
        request={},
        summary={"error_code": code, "error_detail": detail},
    )
    assert ingestion_view(task, connection=None)["error_message"] is None


def test_legacy_discovery_failures_remain_readable() -> None:
    """Decode prior activity details and pre-detail source failure inputs."""
    assert (
        durable_safe_detail(ApplicationError("failed", "", _GUIDANCE, type="destination_blocked"))
        == _GUIDANCE
    )
    assert durable_safe_detail(ApplicationError("failed", type="destination_blocked")) is None
    converter = DefaultPayloadConverter()
    payloads = converter.to_payloads([{"task_id": "old", "error_code": "source_unavailable"}])
    (request,) = converter.from_payloads(payloads, [SourceFailureInput])
    assert request.detail is None
