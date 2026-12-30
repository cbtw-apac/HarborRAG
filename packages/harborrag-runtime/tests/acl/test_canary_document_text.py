"""The text a search returns for a canary document that came in through a local folder.

The canary reset accepts a passage only when its text equals the document's text. This
test writes the corpus as files and runs the local-file connector, the shipped parser and
chunking configuration, the release path and the retrieval engine. A change that puts a
title or a heading into a passage then fails here, not in every reset of a dev stack.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from harborrag_adapters.connectors import LocalFileConfig, LocalFileConnector
from harborrag_core.chunking import ConnectorType
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ports.canary import SinkSource
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import Action, Narrowing
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CanaryDocument,
    canary_documents,
    canary_source_scope_id,
)
from harborrag_engine.ingestion.release.dependencies import DocumentReleaseDependencies
from harborrag_engine.ingestion.source.models import SourceIngestionRequest
from harborrag_engine.retrieval import RetrievalLane
from harborrag_engine.retrieval.service.contracts import RetrievalOptions
from harborrag_engine.security import AccessRequest
from harborrag_runtime.config import load_parser_catalog
from harborrag_runtime.config.chunking import chunking_settings_from
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.ingestion import SourceIngestionService
from harborrag_runtime.ingestion.document.normalizers import (
    default_source_document_normalizer_builder,
)
from harborrag_runtime.ingestion.runtime_builder import build_default_chunker
from harborrag_runtime.testing import acl_live_world
from harborrag_runtime.testing.acl_live_world import CanaryEndpoints, live_canary_world
from harborrag_runtime.testing.acl_release_sink import ReleaseSourceSink
from harborrag_runtime.testing.release_doubles import ReleaseStores, release_dependencies

pytestmark = [pytest.mark.acl, pytest.mark.asyncio]

SHIPPED_CONFIG = Path(__file__).resolve().parents[4] / "config" / "ingestion"


def _shipped_dependencies(stores: ReleaseStores) -> DocumentReleaseDependencies:
    """Return the release ports with the shipped parser, normalizer and chunker."""
    settings = RuntimeSettings(
        parser_config_path=SHIPPED_CONFIG / "parsers.yaml",
        chunking_config_path=SHIPPED_CONFIG / "chunking.yaml",
    )
    chunking = chunking_settings_from(settings)
    return replace(
        release_dependencies(stores),
        parser=load_parser_catalog(settings.parser_config_path).build_harbor_parser(),
        normalizer=default_source_document_normalizer_builder().build(),
        chunker=build_default_chunker(config=chunking.config, refiner=chunking.refiner),
    )


@pytest.fixture
def folder_endpoints(
    live_endpoints: CanaryEndpoints, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CanaryEndpoints:
    """The live endpoints, with every world opened on them reading documents from files."""

    class FolderSink(ReleaseSourceSink):
        """Release sink that writes each source's folder and runs the real connector over it."""

        async def ingest(
            self, source: SinkSource, documents: Sequence[CanaryDocument], *, tenant_id: TenantId
        ) -> None:
            """Write the documents as files, then run one source ingestion of the folder."""
            folder = tmp_path / "mount" / tenant_id / source.source_key
            folder.mkdir(parents=True)
            for document in documents:
                (folder / document.name).write_text(document.text, encoding="utf-8")
            connection = await self._connection(source, tenant_id)
            release = self._services.release
            await release.provision(tenant_id=tenant_id)
            run = await SourceIngestionService(
                control=self._stores.ingestion, documents=release
            ).ingest(
                SourceIngestionRequest(
                    tenant_id=tenant_id,
                    task_id=f"run-{source.source_key}",
                    connector_name=source.source_key,
                    connector_type=ConnectorType.LOCAL,
                    connection_id=connection.source_key,
                    source_scope_id=canary_source_scope_id(source.source_key),
                    configuration_fingerprint="canary-folder",
                    processing=self._processing,
                    labels=SourceLabels(tenant_id, source.project_id, source.source_id),
                ),
                LocalFileConnector(LocalFileConfig(source_path=str(folder), fail_on_error=True)),
            )
            assert (run.published, run.failed) == (len(documents), 0)

    monkeypatch.setattr(acl_live_world, "release_dependencies", _shipped_dependencies)
    monkeypatch.setattr(acl_live_world, "ReleaseSourceSink", FolderSink)
    return live_endpoints


async def test_a_hit_s_text_is_the_document_s_text_and_nothing_more(
    folder_endpoints: CanaryEndpoints,
) -> None:
    """Every corpus document's sparse search returns a passage equal to the document.

    Mutant killed: a title, heading or path put before a passage's text, which the reset's
    comparison would never accept, so every reset would fail after revoking the old keys.
    """
    tenants = {project.key: project.tenant_id for project in CANARY_CORPUS.projects}
    missing: list[str] = []
    async with live_canary_world(folder_endpoints) as world:
        for source in CANARY_CORPUS.sources:
            tenant_id = TenantId(tenants[source.project_key])
            admin_key = world.admin_keys[tenant_id].get_secret_value()
            context = await world.access.check_request(
                await world.access.context_for_key(admin_key),
                AccessRequest(
                    Action.SEARCH,
                    narrowing=Narrowing(
                        source_ids=frozenset({world.last_reset.source_ids[source.key]})
                    ),
                ),
            )
            for document in canary_documents(source):
                report = await world.retrieval.retrieve(
                    document.text,
                    tenant_id=tenant_id,
                    top_k=10,
                    options=RetrievalOptions(lane=RetrievalLane.SPARSE),
                    access=context,
                )
                if document.text not in {result.text for result in report.results}:
                    missing.append(f"{source.key}/{document.name}")

    assert missing == []
