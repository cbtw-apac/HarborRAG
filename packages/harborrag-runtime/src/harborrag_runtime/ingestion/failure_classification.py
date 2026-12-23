"""Ingestion failure classification wired with adapter-level infrastructure errors."""

from __future__ import annotations

from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as ConnectionPoolTimeoutError

from harborrag_adapters.connectors import BlockedDestinationError
from harborrag_adapters.parsers import PageReaderDownError, ParserUnavailableError
from harborrag_adapters.repositories import (
    HarborStorageAuthorizationError,
    HarborStorageConnectionError,
    HarborStorageRateLimitError,
    HarborStorageTimeoutError,
    HarborStorageValidationError,
)
from harborrag_core.ingestion import FailureCategory, IngestionFailureClassifier


def _object_store_errors() -> tuple[type[BaseException], ...]:
    """Return the botocore errors an object store raises, empty without the S3 extra.

    ``ClientError`` is what an unmapped object-store response raises, such as
    ``XMinioStorageFull``, ``SlowDown`` or ``InternalError``. The connection
    errors cover an unreachable endpoint.
    """
    try:
        from botocore.exceptions import (  # type: ignore[import-untyped]  # no stubs
            ClientError,
            HTTPClientError,
        )
        from botocore.exceptions import ConnectionError as EndpointError
    except ImportError:
        return ()
    return (ClientError, HTTPClientError, EndpointError)


INFRASTRUCTURE_ERRORS: tuple[type[BaseException], ...] = (
    HarborStorageConnectionError,
    HarborStorageTimeoutError,
    HarborStorageRateLimitError,
    OperationalError,
    InterfaceError,
    ConnectionPoolTimeoutError,
    *_object_store_errors(),
)


def ingestion_failure_classifier() -> IngestionFailureClassifier:
    """Classifier that treats storage, database and network faults as transient.

    A parser that is not set up on the worker is ``parser_unavailable``, the code the
    Temporal parse activity records, so direct and Temporal runs report it alike. A
    page reader that does not answer is ``page_reader_down`` and is retried. A
    connector request to a private address the operator has not allowed is
    ``destination_blocked`` and is not retried. A request a store rejects, such as a
    Qdrant or S3 400, is ``storage_request_rejected``. Both rejected requests and
    refused storage credentials are permanent configuration failures.
    """
    return IngestionFailureClassifier(
        transient_errors=INFRASTRUCTURE_ERRORS,
        known_failures=(
            (
                ParserUnavailableError,
                FailureCategory.INVALID_CONFIGURATION,
                True,
                "parser_unavailable",
            ),
            (PageReaderDownError, FailureCategory.TRANSIENT, True, "page_reader_down"),
            (
                BlockedDestinationError,
                FailureCategory.INVALID_CONFIGURATION,
                False,
                "destination_blocked",
            ),
            (
                HarborStorageAuthorizationError,
                FailureCategory.INVALID_CONFIGURATION,
                False,
                "storage_authorization_failed",
            ),
            (
                HarborStorageValidationError,
                FailureCategory.INVALID_CONFIGURATION,
                False,
                "storage_request_rejected",
            ),
        ),
    )
