"""A cleanup worker that stalled past its lease cannot undo what happened since."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import update

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.reliability import (
    CLEANUP_LEASE_SECONDS,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import (
    PROJECTION_CLEANUP_JOBS,
)
from harborrag_core.base import utc_now
from harborrag_core.ingestion import (
    CleanupJobState,
    DocumentVersionState,
    ProjectionCleanupJob,
    ProjectionManifest,
)
from harborrag_engine.ingestion.maintenance.cleanup import ProjectionCleanupService
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_runtime.ingestion.maintenance.connection_removal import (
    ConnectionRemovalIncompleteError,
    ConnectionRemovalService,
)

from ...fixtures.connectors import SourceConnector
from ...fixtures.release import (
    build_control_plane,
    build_dependencies,
    build_release_resources,
    release_request,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _outlive_every_lease(control: IngestionControlPlaneDatabase) -> None:
    """Age every cleanup job past its lease."""
    async with control._client.sessions.begin() as session:
        await session.execute(
            update(PROJECTION_CLEANUP_JOBS).values(
                updated_at=utc_now() - timedelta(seconds=CLEANUP_LEASE_SECONDS + 1)
            )
        )


async def test_a_stalled_cleanup_keeps_a_version_that_was_cleaned_and_indexed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The points and graph records of a republished version survive the old worker.

    The version ID is derived from the content, so the document's next sync builds the same
    version again. The stalled worker still holds its manifest.

    Kills the mutant that deletes after a claim was lost: the document would stay published
    without points, and nothing would index it again.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        dependencies = build_dependencies(resources)
        cleanup = ProjectionCleanupService(
            control=control, vector_store=dependencies.vector_store, graph_store=resources.graph
        )
        release = DocumentReleaseService(dependencies)
        await release.provision(tenant_id="default")
        released = await release.release(release_request(source_version="1"), SourceConnector())
        version_id = str(released.document_version_id)
        await control.publisher.retire_removed(document_id=str(released.document_id))
        stalled, resume = asyncio.Event(), asyncio.Event()
        read_manifest = control.reliability.projection_manifest

        async def stall(document_version_id: str) -> ProjectionManifest | None:
            manifest = await read_manifest(document_version_id)
            stalled.set()
            await resume.wait()
            return manifest

        monkeypatch.setattr(control.reliability, "projection_manifest", stall)
        old_worker = asyncio.create_task(cleanup.run_pending(tenant_id="default"))
        async with asyncio.timeout(30):
            await stalled.wait()
            monkeypatch.undo()
            await _outlive_every_lease(control)
            taken_over = await cleanup.run_pending(tenant_id="default")
            await release.release(release_request(source_version="1"), SourceConnector())
            points = {name: len(found) for name, found in resources.vectors.points.items()}
            nodes = set(resources.graph.nodes)
            resume.set()
            late = await old_worker

        version = await control.document_versions.get_version(version_id)
        assert taken_over.completed == 1
        assert (late.claimed, late.completed, late.failed) == (1, 0, 0)
        assert version is not None and version.state == DocumentVersionState.ACTIVE
        assert sum(points.values()) > 0
        assert {name: len(found) for name, found in resources.vectors.points.items()} == points
        assert set(resources.graph.nodes) == nodes


async def test_a_removal_that_loses_a_cleanup_waits_for_the_worker_that_took_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass whose job went to another worker stops, and leaves that job alone.

    Mutants killed: a pass that goes on as if the version were clean, and would purge its
    records; a drain that asks for the same job forever.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        dependencies = build_dependencies(resources)
        release = DocumentReleaseService(dependencies)
        await release.provision(tenant_id="default")
        released = await release.release(release_request(source_version="1"), SourceConnector())
        reliability = control.reliability
        renew = reliability.renew_cleanup

        async def renew_too_late(claim: ProjectionCleanupJob) -> bool:
            await _outlive_every_lease(control)
            assert await reliability.claim_cleanup(claim.cleanup_job_id) is not None
            return await renew(claim)

        monkeypatch.setattr(reliability, "renew_cleanup", renew_too_late)
        removal = ConnectionRemovalService(
            control=control,
            cleanup=ProjectionCleanupService(
                control=control, vector_store=dependencies.vector_store, graph_store=resources.graph
            ),
            graph=resources.graph,
        )

        async with asyncio.timeout(30):
            with pytest.raises(ConnectionRemovalIncompleteError, match="another worker"):
                await removal.remove(tenant_id="default", source_key="local-docs", purge=True)

        job = await reliability.cleanup_for_version(str(released.document_version_id))
        assert job is not None
        assert (job.status, job.attempt_count) == (CleanupJobState.RUNNING, 2)
