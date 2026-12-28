"""Temporal form of the processing-profile check, retryable so another worker can take over."""

from __future__ import annotations

from typing import Any

from temporalio.exceptions import ApplicationError

from harborrag_core.ingestion.run_contracts import RunSettings
from harborrag_runtime.ingestion.source.service import ProcessingProfileMismatchError


def require_processing_for_activity(
    sources: Any,
    processing: object,
    run_settings: RunSettings | None,
) -> None:
    """Check a submitted processing identity inside an activity.

    The error is an ``ApplicationError`` that stays retryable. A plain ``ValueError`` would
    be classified as permanent, so a worker that has not restarted yet would fail a run an
    updated worker could have done. The discovery retry policy bounds the attempts.

    Raises:
        ApplicationError: The identity differs from this worker's build.
    """
    try:
        sources.require_expected_processing(processing, run_settings)
    except ProcessingProfileMismatchError as error:
        raise ApplicationError(str(error), type="processing_profile_mismatch") from error
