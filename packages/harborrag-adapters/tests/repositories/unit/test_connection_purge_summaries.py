"""A purge takes the cached summaries of its connection along, and no other connection's."""

from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest
from sqlalchemy import insert, select

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.summary_schema import (
    SUMMARY_BINDINGS,
    SUMMARY_CACHE,
)
from harborrag_core.base import utc_now
from harborrag_core.topology.derived import DescriptionOutput, DescriptionPacket
from harborrag_engine.topology.summary_reducer import SummaryReducer

from .ingestion_control_fixtures import make_control_plane, source_identity
from .test_summary_projection import binding, node, prepare

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

WIKI: Final = source_identity().connection_id


class _Writer:
    """Model double that describes any input the same way."""

    async def generate(
        self, packets: tuple[DescriptionPacket, ...], *, max_words: int
    ) -> DescriptionOutput:
        """Return the description, citing the first packet."""
        del max_words
        return DescriptionOutput(
            description="Deploy on Monday.",
            cited_packet_ids=(packets[0].packet_id,),
            complete=True,
        )


async def _register(control: IngestionControlPlaneDatabase, scope: str, connection_id: str) -> None:
    """Register one source scope of a connection of tenant ``DEFAULT``."""
    await control.source_scans.register_scope(
        source_scope_id=scope,
        connector_type="confluence",
        connection_id=connection_id,
        configuration_fingerprint="connection-1",
    )


async def _cached(control: IngestionControlPlaneDatabase) -> set[tuple[str, str]]:
    """Return the tenant and key of every cached summary."""
    cache = SUMMARY_CACHE.c
    async with control._client.sessions() as session:
        rows = await session.execute(select(cache.tenant_id, cache.generation_key))
        return {(tenant_id, key) for tenant_id, key in rows}


async def test_a_purge_deletes_what_a_model_wrote_about_the_connection(tmp_path: Path) -> None:
    """The reducer caches a summary twice, and only one of the two keys is in a binding.

    Mutants killed: the cache left out of the purge; its rows looked for once the bindings
    that name them are gone; the row under the other key left behind with the same text.
    """
    async with make_control_plane(tmp_path) as control:
        await _register(control, source_identity().source_scope_id, WIKI)
        version = await prepare(control)
        lease = await control.summaries.claim("DEFAULT")
        snapshot = await control.summaries.snapshot(lease)
        reducer = SummaryReducer("DEFAULT", lease.policy, control.summaries, _Writer())
        card, key = await reducer.reduce("DocumentVersion", {"name": "Guide"}, ("Page text.",))
        summary = binding(lease, snapshot, node(version)).model_copy(
            update={"card": card, "generation_key": key, "artifact_hash": card.artifact_hash}
        )
        await control.summaries.accept(lease, snapshot, summary, node(version))
        await control.summaries.finish(lease)
        await control.publisher.retire_removed(document_id=str(version.document_id))
        job = await control.reliability.cleanup_for_version(str(version.document_version_id))
        assert job is not None
        claim = await control.reliability.claim_cleanup(job.cleanup_job_id)
        assert claim is not None
        await control.reliability.complete_cleanup(claim)
        cached_before = await _cached(control)

        await control.connection_records.purge(tenant_id="DEFAULT", connection_id=WIKI)

        assert len(cached_before) == 2
        assert ("DEFAULT", key) in cached_before
        assert await _cached(control) == set()


async def test_a_purge_keeps_every_summary_another_owner_may_still_use(tmp_path: Path) -> None:
    """Two connections with the same content share one cached summary, which must stay.

    One that no binding names may belong to a run that has not finished yet, so it stays too.

    Mutants killed: a shared summary deleted, under either of its keys; one shared by two
    scopes of the purged connection kept; one that no binding names deleted; another
    tenant's deleted, or taken for a reason to keep this one's.
    """
    bindings = [
        ("DEFAULT", "scope-wiki", "own"),
        ("DEFAULT", "scope-wiki-archive", "own"),
        ("DEFAULT", "scope-wiki", "shared"),
        ("DEFAULT", "scope-other", "shared"),
        ("DEFAULT", "scope-other", "theirs"),
        ("OTHER", "scope-other", "own"),
    ]
    own = {("DEFAULT", "own"): "own text"}
    kept = {
        ("DEFAULT", "shared"): "shared text",
        ("DEFAULT", "model call of shared"): "shared text",
        ("DEFAULT", "theirs"): "their text",
        ("DEFAULT", "unnamed"): "other text",
        ("OTHER", "own"): "own text",
    }
    async with make_control_plane(tmp_path) as control:
        await _register(control, "scope-wiki", WIKI)
        await _register(control, "scope-wiki-archive", WIKI)
        await _register(control, "scope-other", "other")
        async with control._client.sessions.begin() as session:
            await session.execute(
                insert(SUMMARY_BINDINGS),
                [
                    {
                        "tenant_id": tenant_id,
                        "node_key": f"{scope}/{key}",
                        "source_scope_id": scope,
                        "binding": {"generation_key": key},
                        "node": {},
                    }
                    for tenant_id, scope, key in bindings
                ],
            )
            await session.execute(
                insert(SUMMARY_CACHE),
                [
                    {
                        "tenant_id": tenant_id,
                        "generation_key": key,
                        "artifact_hash": text,
                        "card": {},
                        "created_at": utc_now(),
                    }
                    for (tenant_id, key), text in {**own, **kept}.items()
                ],
            )

        await control.connection_records.purge(tenant_id="DEFAULT", connection_id=WIKI)

        assert await _cached(control) == set(kept)
