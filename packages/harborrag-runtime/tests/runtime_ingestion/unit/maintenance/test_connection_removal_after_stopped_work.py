"""A connection removal finishes what a stopped ingestion or a stopped cleanup left behind."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio

from harborrag_core.ingestion import CleanupJobState, DocumentVersionState
from harborrag_engine.ingestion.maintenance.cleanup import ProjectionCleanupService
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_runtime.ingestion.maintenance.connection_removal import ConnectionRemovalService

from ...fixtures.connectors import SourceConnector
from ...fixtures.release import (
    ReleaseResources,
    build_control_plane,
    build_dependencies,
    build_release_resources,
    release_request,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_CONNECTION = {"tenant_id": "default", "source_key": "local-docs"}


@dataclass(frozen=True)
class _World:
    """An ingestion and the removal of its connection over the same stores.

    Attributes:
        resources: SQLite control plane and in-memory stores.
        release: Ingests the connection's one document.
        cleanup: Deletes retired versions' projections.
        removal: Removes the connection.
    """

    resources: ReleaseResources
    release: DocumentReleaseService
    cleanup: ProjectionCleanupService
    removal: ConnectionRemovalService

    @property
    def stored_points(self) -> int:
        """Points in every collection of the vector store."""
        return sum(len(points) for points in self.resources.vectors.points.values())


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[_World]:
    """Yield an ingestion and a removal over a new SQLite control plane."""
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        dependencies = build_dependencies(resources)
        cleanup = ProjectionCleanupService(
            control=control, vector_store=dependencies.vector_store, graph_store=resources.graph
        )
        release = DocumentReleaseService(dependencies)
        await release.provision(tenant_id="default")
        await control.source_scans.register_scope(
            source_scope_id="docs",
            tenant_id="default",
            connector_type="local",
            connection_id="local-docs",
            configuration_fingerprint="local-config-v1",
        )
        yield _World(
            resources,
            release,
            cleanup,
            ConnectionRemovalService(control=control, cleanup=cleanup, graph=resources.graph),
        )


async def _stop_ingestion_after_indexing(world: _World, monkeypatch: pytest.MonkeyPatch) -> str:
    """Stop the document's ingestion between indexing and publishing; return its version ID."""
    stopped: list[str] = []

    async def stop(document_version_id: str) -> None:
        stopped.append(document_version_id)
        raise asyncio.CancelledError

    with monkeypatch.context() as patched:
        patched.setattr(world.resources.control.document_versions, "mark_verified", stop)
        with pytest.raises(asyncio.CancelledError):
            await world.release.release(release_request(source_version="1"), SourceConnector())
    assert world.stored_points > 0
    return stopped[0]


@pytest.mark.parametrize("purge", [False, True])
async def test_a_removal_cleans_the_points_of_an_ingestion_that_stopped_before_publishing(
    world: _World, monkeypatch: pytest.MonkeyPatch, *, purge: bool
) -> None:
    """Points of a version that was indexed but never published leave with the connection.

    Its worker died, so nothing retired the version or queued its cleanup.

    Mutants killed: a removal that starts from the published documents only, which leaves
    the version's text in the vector store for good; the clean-up done for a purge only.
    """
    version_id = await _stop_ingestion_after_indexing(world, monkeypatch)

    summary = await world.removal.remove(**_CONNECTION, purge=purge)

    assert (summary.documents_retired, summary.cleanup_completed) == (0, 1)
    assert world.stored_points == 0
    assert {node.source_scope_id for node in world.resources.graph.nodes.values()} <= {None}
    version = await world.resources.control.document_versions.get_version(version_id)
    assert (version is None) is purge


async def test_a_version_whose_points_a_removal_deleted_is_indexed_again_after_a_revival(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection created again after its removal gets its points back on the next sync.

    Kills the mutant that cleans the version but leaves its state: the next sync would
    resume it as already indexed and publish a document without points.
    """
    version_id = await _stop_ingestion_after_indexing(world, monkeypatch)
    await world.removal.remove(**_CONNECTION)
    removed = await world.resources.control.document_versions.get_version(version_id)

    result = await world.release.release(release_request(source_version="1"), SourceConnector())

    assert removed is not None and removed.state == DocumentVersionState.FAILED
    assert (result.published, str(result.document_version_id)) == (True, version_id)
    assert world.stored_points > 0


async def test_a_pass_that_stops_while_queueing_a_cleanup_leaves_it_to_the_next(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version indexed again after an earlier cleanup is not lost to a failed pass.

    Kills the mutant that marks the version failed before it queues the cleanup: with the
    earlier job finished, the next pass would take the failed version for a cleaned one.
    """
    reliability = world.resources.control.reliability
    version_id = await _stop_ingestion_after_indexing(world, monkeypatch)
    version = await world.resources.control.document_versions.get_version(version_id)
    assert version is not None
    earlier = await reliability.enqueue_cleanup(
        document_id=str(version.document_id), document_version_id=version_id
    )
    claim = await reliability.claim_cleanup(earlier.cleanup_job_id)
    assert claim is not None
    assert await reliability.complete_cleanup(claim)

    async def refuse(**_: object) -> None:
        raise ConnectionResetError("database went away")

    with monkeypatch.context() as patched:
        patched.setattr(reliability, "enqueue_cleanup", refuse)
        with pytest.raises(ConnectionResetError):
            await world.removal.remove(**_CONNECTION)
    await world.removal.remove(**_CONNECTION)

    assert world.stored_points == 0


async def test_a_cancelled_cleanup_can_be_claimed_again_at_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal cancelled during a cleanup leaves the job to its next pass.

    An API that shuts down, or a pass that loses its hold, cancels the step it runs. The
    cancellation still reaches the caller.

    Mutants killed: only ordinary errors marked on the job, which leaves it running with no
    worker; the cancellation swallowed, which lets a pass go on without its hold.
    """
    control = world.resources.control
    released = await world.release.release(release_request(source_version="1"), SourceConnector())
    deleting = asyncio.Event()

    async def hang(*_: object, **__: object) -> None:
        deleting.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patched:
        patched.setattr(world.resources.graph, "delete_version", hang)
        removal = asyncio.create_task(world.removal.remove(**_CONNECTION))
        async with asyncio.timeout(10):
            await deleting.wait()
        removal.cancel()
        with pytest.raises(asyncio.CancelledError):
            await removal
    interrupted = await control.reliability.cleanup_for_version(str(released.document_version_id))
    summary = await world.removal.remove(**_CONNECTION, purge=True)

    assert interrupted is not None and interrupted.status == CleanupJobState.FAILED
    assert summary.cleanup_completed == 1
    assert world.stored_points == 0


async def test_a_cancelled_cleanup_stays_cancelled_when_its_job_cannot_be_updated(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database error while the job is given back does not replace the cancellation.

    Kills the mutant that lets the error out: the caller would record a failed removal
    instead of stopping.
    """
    await world.release.release(release_request(source_version="1"), SourceConnector())

    async def cancel(*_: object, **__: object) -> None:
        raise asyncio.CancelledError

    async def refuse(*_: object, **__: object) -> None:
        raise ConnectionResetError("database went away")

    monkeypatch.setattr(world.resources.graph, "delete_version", cancel)
    monkeypatch.setattr(world.resources.control.reliability, "fail_cleanup", refuse)

    with pytest.raises(asyncio.CancelledError):
        await world.removal.remove(**_CONNECTION)
