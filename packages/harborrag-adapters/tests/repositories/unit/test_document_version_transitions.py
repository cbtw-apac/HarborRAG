"""The SQL repository moves a document version exactly when core's policy allows it."""

from __future__ import annotations

from itertools import product
from pathlib import Path

import pytest
from sqlalchemy import update

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_adapters.repositories.database.ingestion_control.schema import DOCUMENT_VERSIONS
from harborrag_core.contracts import HarborConflictError
from harborrag_core.ingestion import DocumentVersionState, DocumentVersionTransitionPolicy

from .ingestion_control_fixtures import candidate, sqlite_client

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_transition_follows_the_core_policy_for_every_pair_of_states(tmp_path: Path) -> None:
    client = sqlite_client(tmp_path / "control-plane.db")
    version = candidate("release guide body")
    version_id = str(version.document_version_id)
    policy = DocumentVersionTransitionPolicy()
    moved: set[tuple[DocumentVersionState, DocumentVersionState]] = set()
    async with IngestionControlPlaneDatabase(client, create_schema=True) as control_plane:
        versions = control_plane.document_versions
        await versions.create_candidate(version)
        for current, target in product(DocumentVersionState, repeat=2):
            async with client.sessions.begin() as session:
                await session.execute(update(DOCUMENT_VERSIONS).values(status=current.value))
            try:
                await versions.transition(version_id, target)
            except HarborConflictError:
                continue
            stored = await versions.get_version(version_id)
            assert stored is not None
            assert stored.state == target
            moved.add((current, target))

    assert moved == {
        pair for pair in product(DocumentVersionState, repeat=2) if policy.allows(*pair)
    }
