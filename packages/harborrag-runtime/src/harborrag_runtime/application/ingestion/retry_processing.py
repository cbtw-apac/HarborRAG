"""Refusal of retries whose run was processed with another processing profile.

A retry replays stored artifacts under the profile they were built with, and a worker
rejects a profile it does not build itself, so every document of such a retry would fail.
"""

from __future__ import annotations

import logging
from dataclasses import fields

from harborrag_core.contracts.errors import HarborValidationError, IngestionRetryConflictError
from harborrag_core.ingestion import IngestionTask
from harborrag_core.ingestion.run_contracts import RunSettings, SourceSubmission
from harborrag_core.observability.log_events import FailureKind, log_failure
from harborrag_engine.ingestion.failure_inbox import root_run
from harborrag_engine.ingestion.recovery import stored_processing_profile
from harborrag_runtime.config.settings import RuntimeSettings

from .ports import ExpectedProcessing, PublicTaskStore

logger = logging.getLogger("harborrag.runtime.application.ingestion.retry_processing")


async def require_current_processing(
    store: PublicTaskStore,
    original: IngestionTask,
    expected_processing: ExpectedProcessing,
    *,
    settings: RuntimeSettings,
) -> None:
    """Refuse to retry a run that this deployment would now process differently.

    A retry run stores no profile and replays the one of its root run, so the root run is
    compared. When either profile cannot be determined, such as for a run that stored none, the
    retry goes ahead and the worker's own check decides.

    Args:
        store: The run registry.
        original: The run whose failed documents are to be retried.
        expected_processing: Builds the profile the run would get now.
        settings: Runtime settings of this deployment.

    Raises:
        IngestionRetryConflictError: The run's profile differs from the one built now.
        RetiredParserSettingsError: The run pinned parser settings that no longer exist.
    """
    root = await store.get(await root_run(store, original.task_id)) or original
    request = root.request
    run_settings = RunSettings.from_json(request.get("run_settings"))
    submission = SourceSubmission(
        task_id=root.task_id,
        tenant_id=str(request["tenant_id"]),
        connector_name=str(request["connector_name"]),
        connection_id=str(request["connection_id"]),
    )
    try:
        stored = stored_processing_profile(request)
        expected = await expected_processing(
            settings,
            submission,
            configuration_fingerprint=str(request["configuration_fingerprint"]),
            run_settings=run_settings,
        )
    except (HarborValidationError, ValueError) as error:
        log_failure(
            logger,
            "ingestion.retry_processing_check_skipped",
            error,
            FailureKind.EXPECTED,
            task_id=original.task_id,
            tenant_id=submission.tenant_id,
            connection_id=submission.connection_id,
        )
        return
    differing = [
        field.name
        for field in fields(expected)
        if getattr(stored, field.name) != getattr(expected, field.name)
    ]
    if differing:
        raise IngestionRetryConflictError(
            "The ingestion was processed with a different processing configuration "
            f"({', '.join(differing)}), so its failed documents cannot be retried. "
            "Start a new ingestion of the connection instead."
        )
