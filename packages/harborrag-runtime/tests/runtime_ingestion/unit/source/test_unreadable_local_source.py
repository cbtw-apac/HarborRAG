"""A run on a folder HarborRAG may not read stops on its first attempt."""

from __future__ import annotations

import errno
from pathlib import Path

import pytest
from temporalio.exceptions import ApplicationError

from harborrag_runtime.ingestion.connections import build_connector
from harborrag_runtime.ingestion.observability import IngestionTelemetry
from harborrag_runtime.temporal.activity_observability import ActivityObservability
from runtime_ingestion.connection_support import resolved_connection

pytestmark = pytest.mark.unit


def test_an_unreadable_folder_ends_discovery_without_a_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Temporal is told not to retry, and its history names the reason and not the folder.

    The denial is raised by hand, so the test also holds when run as root. Mutant killed:
    the permission error reaching Temporal as an unknown error, which it retries for
    minutes before the run fails.
    """
    source = tmp_path / "acme-notes"
    source.mkdir()
    monkeypatch.setenv("HARBORRAG_LOCAL_SOURCE_ROOT", str(tmp_path))
    connection = resolved_connection("local_file", config={"source_path": str(source)})
    real_exists = Path.exists

    def exists(path: Path, *, follow_symlinks: bool = True) -> bool:
        if path == source:
            raise PermissionError(errno.EACCES, "Permission denied", str(source))
        return real_exists(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "exists", exists)

    with pytest.raises(ApplicationError) as failed:
        with ActivityObservability(IngestionTelemetry()).boundary("DiscoverSourceItems"):
            build_connector(connection.snapshot, {})

    assert failed.value.type == "authorization_failed"
    assert failed.value.non_retryable is True
    assert "acme-notes" not in str(failed.value)
