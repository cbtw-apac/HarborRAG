"""In-memory canary sink over the in-memory access store, for the reset's tests.

It registers each project and source in the store, so grants can name them, and records
the documents of each ingestion instead of indexing them. Its IDs differ from the corpus's
``canary_*_id`` helpers on purpose, so a reset that derives IDs itself fails its tests.
"""

from __future__ import annotations

from collections.abc import Sequence

from harborrag_core.contracts.errors import (
    HarborInUseError,
    HarborNotFoundError,
    HarborUnavailableError,
    UnknownReferenceError,
)
from harborrag_core.ports.canary import CanarySourceSink, SinkSource
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CanaryCorpus,
    CanaryDocument,
    CanaryProject,
    CanarySource,
    require_test_tenant,
)
from harborrag_core.testing.access_fakes import InMemoryAccessStore

FOREIGN_PROJECT_ID = ProjectId("prj_sink_foreign")
"""Project of every source added with ``add_foreign_source``."""


def _project_id(project_key: str) -> ProjectId:
    return ProjectId(f"prj_sink_{project_key}")


def _source_id(source_key: str) -> SourceId:
    return SourceId(f"src_sink_{source_key}")


class InMemoryCanarySink(CanarySourceSink):
    """Canary sink held in memory that registers its projects and sources in the store.

    Like a connection purge, ``remove_source`` refuses while a grant names the source, and
    ``ensure_source`` refuses a source whose project was never ensured in its tenant. Every
    port method refuses a tenant that is not a test tenant of ``corpus``.

    Args:
        store: Store that gets each project and source and tells which grants name a source.
        corpus: The definition whose test tenants the sink may touch.

    Attributes:
        ingested: Document names of each source's last ingestion, by source key.
        calls: Name of each port method called, in order.
        fail_ingest: Key of the source whose ingestion raises, or ``None``.
    """

    ingested: dict[str, tuple[str, ...]]
    calls: list[str]
    fail_ingest: str | None

    def __init__(self, store: InMemoryAccessStore, *, corpus: CanaryCorpus = CANARY_CORPUS) -> None:
        """Start with no projects or sources registered by this sink."""
        self._store = store
        self._corpus = corpus
        self._held: dict[TenantId, dict[str, SinkSource]] = {}
        self._projects: set[tuple[TenantId, ProjectId]] = set()
        self.ingested = {}
        self.calls = []
        self.fail_ingest = None

    def add_foreign_source(self, tenant_id: str, source_key: str) -> None:
        """Hold a source the corpus does not name, as someone else's connection would be.

        Not counted in ``calls``, and not registered in the store.
        """
        source = SinkSource(source_key, FOREIGN_PROJECT_ID, _source_id(source_key))
        self._tenant(TenantId(tenant_id))[source_key] = source

    async def sources(self, tenant_id: TenantId) -> tuple[SinkSource, ...]:
        """List the tenant's sources by key."""
        require_test_tenant(tenant_id, self._corpus)
        self.calls.append("sources")
        held = self._tenant(tenant_id)
        return tuple(held[key] for key in sorted(held))

    async def ensure_project(self, project: CanaryProject) -> ProjectId:
        """Register the project in the store and return its sink ID."""
        require_test_tenant(project.tenant_id, self._corpus)
        self.calls.append("ensure_project")
        project_id = _project_id(project.key)
        self._store.add_project(TenantId(project.tenant_id), project_id)
        self._projects.add((TenantId(project.tenant_id), project_id))
        return project_id

    async def ensure_source(self, source: CanarySource, *, tenant_id: TenantId) -> SinkSource:
        """Hold the source and register it in the store under its project's sink ID.

        A project not ensured in ``tenant_id`` raises ``UnknownReferenceError``.
        """
        require_test_tenant(tenant_id, self._corpus)
        self.calls.append("ensure_source")
        held = SinkSource(
            source.key,
            _project_id(source.project_key),
            _source_id(source.key),
            project_key=source.project_key,
        )
        if (tenant_id, held.project_id) not in self._projects:
            raise UnknownReferenceError(
                "project not found in tenant", details={"field": "project_id"}
            )
        self._store.put_source(tenant_id, held.project_id, held.source_id)
        self._tenant(tenant_id)[source.key] = held
        return held

    async def remove_source(self, source: SinkSource, *, tenant_id: TenantId) -> None:
        """Stop holding the source, unless a grant still names it.

        ``HarborInUseError`` lists the grants in ``details["grant_ids"]``. A source the
        tenant does not hold raises ``HarborNotFoundError``.
        """
        require_test_tenant(tenant_id, self._corpus)
        self.calls.append("remove_source")
        grant_ids = await self._store.grants_naming(
            tenant_id, project_id=source.project_id, source_id=source.source_id
        )
        if grant_ids:
            raise HarborInUseError(
                "an access grant still names this source; revoke it first",
                details={"grant_ids": list(grant_ids)},
            )
        if self._tenant(tenant_id).pop(source.source_key, None) is None:
            raise HarborNotFoundError("not found")

    async def ingest(
        self, source: SinkSource, documents: Sequence[CanaryDocument], *, tenant_id: TenantId
    ) -> None:
        """Record the document names, or raise for the source named by ``fail_ingest``.

        That source raises ``HarborUnavailableError`` naming its key, and is not recorded.
        """
        require_test_tenant(tenant_id, self._corpus)
        self.calls.append("ingest")
        if source.source_key == self.fail_ingest:
            raise HarborUnavailableError(f"ingestion of canary source {source.source_key} failed")
        self.ingested[source.source_key] = tuple(document.name for document in documents)

    def _tenant(self, tenant_id: TenantId) -> dict[str, SinkSource]:
        return self._held.setdefault(tenant_id, {})
