"""A connection's indexed versions that no cleanup covers are found and block its purge."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import insert, select, text

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.connection_records import (
    ConnectionRecordRepository,
    UnfinishedCleanupError,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    DOCUMENT_FAILURES,
)
from harborrag_adapters.repositories.database.ingestion_control.summary_schema import (
    SUMMARY_BINDINGS,
)
from harborrag_core.chunking import ConnectorType
from harborrag_core.ingestion import (
    DocumentFailure,
    DocumentVersionCandidate,
    DocumentVersionState,
    FailureCategory,
    SourceIdentity,
)

from .ingestion_control_fixtures import advance_to_verified, candidate, make_control_plane

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_WIKI = {"tenant_id": "DEFAULT", "connection_id": "wiki"}
_OPERATOR_CANCEL = text(
    """
    UPDATE projection_cleanup_jobs
    SET status = 'CANCELLED',
        last_error_code = 'cancelled_by_operator',
        completed_at = CURRENT_TIMESTAMP,
        updated_at = CURRENT_TIMESTAMP
    WHERE cleanup_job_id = :cleanup_job_id AND status = 'FAILED'
    """
)
"""The statement the troubleshooting page gives for a cleanup that cannot succeed."""


def _version(item: str, connection_id: str = "wiki") -> DocumentVersionCandidate:
    """Return the first version of one page of ``connection_id``."""
    return candidate(
        item,
        source=SourceIdentity(
            tenant_id="DEFAULT",
            connector_type=ConnectorType.CONFLUENCE,
            connection_id=connection_id,
            source_item_id=item,
            source_scope_id=f"scope-{connection_id}",
        ),
    )


async def _clean(control_plane: IngestionControlPlaneDatabase, version_id: str) -> None:
    """Run the version's queued cleanup to completion, as a worker would."""
    job = await control_plane.reliability.cleanup_for_version(version_id)
    assert job is not None
    claim = await control_plane.reliability.claim_cleanup(job.cleanup_job_id)
    assert claim is not None
    assert await control_plane.reliability.complete_cleanup(claim)


async def _uncleaned_ids(records: ConnectionRecordRepository) -> list[str]:
    """Return the version IDs the repository reports for the wiki connection."""
    return [version.document_version_id for version in await records.uncleaned_versions(**_WIKI)]


async def test_a_staged_version_is_uncleaned_until_it_failed_and_was_cleaned(
    tmp_path: Path,
) -> None:
    """A version indexed by a run that ended midway is reported, then blocks the purge.

    Its job may be missing, or finished for an earlier staging, so its state decides. The
    other connection's staged version is never reported.

    Mutants killed: only the job table read, which finds nothing for a version without a
    job; a version with an old finished job skipped; the connection filter dropped; the
    purge going ahead, which deletes the manifest that alone names the version's points.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        records, reliability = control_plane.connection_records, control_plane.reliability
        staged, theirs = _version("page-1"), _version("page-2", "other")
        await advance_to_verified(control_plane, staged)
        await advance_to_verified(control_plane, theirs)
        version_id = str(staged.document_version_id)

        without_job = await _uncleaned_ids(records)
        with pytest.raises(UnfinishedCleanupError):
            await records.purge(**_WIKI)
        await reliability.enqueue_cleanup(
            document_id=str(staged.document_id), document_version_id=version_id
        )
        await _clean(control_plane, version_id)
        with_finished_job = await _uncleaned_ids(records)
        with pytest.raises(UnfinishedCleanupError):
            await records.purge(**_WIKI)
        await control_plane.document_versions.transition(version_id, DocumentVersionState.FAILED)

        assert (without_job, with_finished_job) == ([version_id], [version_id])
        assert await _uncleaned_ids(records) == []
        assert (await records.purge(**_WIKI)).documents == 1


async def test_a_version_without_a_manifest_needs_no_cleanup(tmp_path: Path) -> None:
    """A run that stopped before indexing left no points, so nothing has to be cleaned.

    Kills the mutant that asks for a cleanup of every unpublished version.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        captured = _version("page-1")
        await control_plane.document_versions.create_candidate(captured)
        await control_plane.document_versions.transition(
            str(captured.document_version_id), DocumentVersionState.RAW_CAPTURED
        )

        assert await _uncleaned_ids(control_plane.connection_records) == []
        assert (await control_plane.connection_records.purge(**_WIKI)).documents == 1


async def test_a_failed_version_whose_cleanup_an_operator_cancelled_is_not_uncleaned(
    tmp_path: Path,
) -> None:
    """A failed version counts without a job, and not once an operator cancelled its job.

    The operator deletes the points by hand first and then cancels the job with the
    statement of the troubleshooting page, so the removal it blocked can finish.

    Mutants killed: a failed version without a job passed over; the operator's cancelled
    job reported, which would queue it again on every pass.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        records, reliability = control_plane.connection_records, control_plane.reliability
        failed = _version("page-1")
        await advance_to_verified(control_plane, failed)
        version_id = str(failed.document_version_id)
        await control_plane.document_versions.transition(version_id, DocumentVersionState.FAILED)

        without_job = await _uncleaned_ids(records)
        job = await reliability.enqueue_cleanup(
            document_id=str(failed.document_id), document_version_id=version_id
        )
        claim = await reliability.claim_cleanup(job.cleanup_job_id)
        assert claim is not None
        assert await reliability.fail_cleanup(claim, safe_error_code="projection_cleanup_error")
        async with control_plane._client.sessions.begin() as session:
            await session.execute(_OPERATOR_CANCEL, {"cleanup_job_id": job.cleanup_job_id})

        assert without_job == [version_id]
        assert await _uncleaned_ids(records) == []
        assert (await records.purge(**_WIKI)).documents == 1


@pytest.mark.parametrize("earlier_cleanup", ["never_ran", "completed", "cancelled_by_operator"])
async def test_a_version_that_failed_again_after_a_replay_is_uncleaned(
    tmp_path: Path, earlier_cleanup: str
) -> None:
    """The cleanup of an earlier indexing says nothing about the points of a later one.

    A replay indexes the version again. When the worker dies between marking it failed and
    queueing its cleanup, only the earlier job is left.

    Mutants killed: a replay that leaves a finished job as it is, or keeps the operator's
    reason on it; a purge that takes any cancelled job for a clean version. Each one drops
    the manifest that alone names the points.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        records, reliability = control_plane.connection_records, control_plane.reliability
        versions = control_plane.document_versions
        failed = _version("page-1")
        await advance_to_verified(control_plane, failed)
        version_id = str(failed.document_version_id)
        await versions.transition(version_id, DocumentVersionState.FAILED)
        job = await reliability.enqueue_cleanup(
            document_id=str(failed.document_id), document_version_id=version_id
        )
        if earlier_cleanup == "completed":
            await _clean(control_plane, version_id)
        if earlier_cleanup == "cancelled_by_operator":
            claim = await reliability.claim_cleanup(job.cleanup_job_id)
            assert claim is not None
            assert await reliability.fail_cleanup(claim, safe_error_code="projection_cleanup_error")
            async with control_plane._client.sessions.begin() as session:
                await session.execute(_OPERATOR_CANCEL, {"cleanup_job_id": job.cleanup_job_id})

        await versions.prepare_replay(version_id)
        await versions.transition(version_id, DocumentVersionState.FAILED)

        assert await _uncleaned_ids(records) == [version_id]
        with pytest.raises(UnfinishedCleanupError):
            await records.purge(**_WIKI)
        await reliability.enqueue_cleanup(
            document_id=str(failed.document_id), document_version_id=version_id
        )
        await _clean(control_plane, version_id)
        assert (await records.purge(**_WIKI)).documents == 1


async def test_a_purge_refuses_a_version_published_after_the_removal_retired_the_rest(
    tmp_path: Path,
) -> None:
    """A sync that publishes during a removal is not purged with its points in place.

    The version is active, so it is not reported as uncleaned: the next pass retires it.

    Kills the mutant whose purge looks at unpublished versions only.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        records = control_plane.connection_records
        late = _version("page-1")
        await advance_to_verified(control_plane, late)
        await control_plane.publisher.publish(
            document_id=str(late.document_id),
            candidate_document_version_id=str(late.document_version_id),
        )

        assert await _uncleaned_ids(records) == []
        with pytest.raises(UnfinishedCleanupError):
            await records.purge(**_WIKI)
        await control_plane.publisher.retire_removed(document_id=str(late.document_id))
        await _clean(control_plane, str(late.document_version_id))
        assert (await records.purge(**_WIKI)).documents == 1


async def test_a_purge_removes_the_failures_and_summary_bindings_of_its_connection(
    tmp_path: Path,
) -> None:
    """A purge leaves no failure record or summary binding of its connection.

    Neither table has a foreign key, so nothing cascades to it. The other connection keeps
    its rows.

    Mutants killed: either table left out of the purge; either delete without the
    connection filter; a delete that runs after the rows its filter reads are gone.
    """
    control_plane = make_control_plane(tmp_path)
    async with control_plane:
        records, reliability = control_plane.connection_records, control_plane.reliability
        for connection_id in ("wiki", "other"):
            await control_plane.source_scans.register_scope(
                source_scope_id=f"scope-{connection_id}",
                connector_type="confluence",
                connection_id=connection_id,
                configuration_fingerprint="connection-1",
            )
            version = _version("page-1", connection_id)
            await control_plane.document_versions.create_candidate(version)
            await reliability.record_failure(
                DocumentFailure(
                    document_id=version.document_id,
                    document_version_id=version.document_version_id,
                    failed_stage="parse",
                    category=FailureCategory.UNSUPPORTED,
                    retryable=False,
                    safe_error_code="unsupported",
                )
            )
        async with records._client.sessions.begin() as session:
            await session.execute(
                insert(SUMMARY_BINDINGS),
                [
                    {
                        "tenant_id": "DEFAULT",
                        "node_key": f"node-{connection_id}",
                        "source_scope_id": f"scope-{connection_id}",
                        "binding": {},
                        "node": {},
                    }
                    for connection_id in ("wiki", "other")
                ],
            )

        await records.purge(**_WIKI)

        async with records._client.sessions() as session:
            failures = list(await session.scalars(select(DOCUMENT_FAILURES.c.document_id)))
            bindings = list(await session.scalars(select(SUMMARY_BINDINGS.c.node_key)))
        assert failures == [str(_version("page-1", "other").document_id)]
        assert bindings == ["node-other"]
