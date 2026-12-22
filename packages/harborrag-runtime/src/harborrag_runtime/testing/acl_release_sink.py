"""Canary sink that writes the corpus into real stores through the release path.

Test support only, and it ships in the wheel, so nothing outside ``testing`` imports it and
it never imports pytest. Every write runs production code: the project and connection
repositories, the release service, the projection cleanup and the connection removal. A
source's connection key is ``<project>/<source key>``, and its documents are ingested under
the source scope ``canary-<source key>``, so connection chat, removal and document counts
all find them. Every method refuses a tenant that is not a corpus test tenant before it
touches anything. Errors name source keys, never document names or text.

Typical usage example:

    sink = ReleaseSourceSink(stores, services, processing=processing_profile())
    tools = CanaryResetTools(admin=admin, access=access, sink=sink)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256

from harborrag_adapters.repositories.database.ingestion_control import (
    IngestionControlPlaneDatabase,
)
from harborrag_core.chunking import ConnectorType
from harborrag_core.contracts.errors import (
    HarborError,
    HarborInUseError,
    HarborNotFoundError,
    UnknownReferenceError,
)
from harborrag_core.domain.connection import Connection, default_source_key
from harborrag_core.domain.project import Project
from harborrag_core.domain.raw_document import RawDocument
from harborrag_core.domain.source import SourceRecord
from harborrag_core.indexing import FilterOperator, VectorFilter, VectorFilterCondition
from harborrag_core.ingestion import (
    AdmissionSnapshot,
    DocumentIdentityBuilder,
    ProcessingProfile,
    SourceAdmissionDecision,
    SourceIdentity,
)
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ports.access import AccessAdminStore
from harborrag_core.ports.canary import CanarySourceSink, SinkSource
from harborrag_core.ports.control_plane import ConnectionRepositoryPort, ProjectRepositoryPort
from harborrag_core.ports.indexing import VectorIndexRepositoryPort
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CanaryCorpus,
    CanaryDocument,
    CanaryProject,
    CanarySource,
    canary_project_id,
    canary_source_id,
    canary_source_scope_id,
    canary_superseded_text,
    require_test_tenant,
)
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion import EVIDENCE_INDEX
from harborrag_engine.ingestion.maintenance.cleanup import ProjectionCleanupService
from harborrag_engine.ingestion.release.models import (
    DocumentReleaseOutcome,
    DocumentReleaseRequest,
)
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_runtime.ingestion.maintenance.connection_removal import ConnectionRemovalService

CANARY_SOURCE_TYPE = "local_file"
"""Source type of every canary connection, as a local folder connection has."""
CONFIGURATION_FINGERPRINT = "canary-corpus-v1"
"""Configuration fingerprint every canary source scope is registered with."""
_MEDIA_TYPE = "text/plain"
_CONNECTOR_TYPE = ConnectorType.LOCAL
_VERSION_FIELD = "document_version_id"
_CLEANUP_PAGE = 100
_SCAN_PAGE = 256


@dataclass(frozen=True)
class ReleaseSinkStores:
    """The stores a release sink reads and writes.

    Attributes:
        projects: Project repository the canary projects go to.
        connections: Connection repository; one connection per canary source.
        ingestion: Ingestion control plane of documents, versions and source scopes.
        grants: Access store that tells which grants still name a source.
        vectors: Vector repository the release path writes points to, read to check them.
    """

    projects: ProjectRepositoryPort
    connections: ConnectionRepositoryPort
    ingestion: IngestionControlPlaneDatabase
    grants: AccessAdminStore
    vectors: VectorIndexRepositoryPort


@dataclass(frozen=True)
class ReleaseSinkServices:
    """The services a release sink writes and removes documents through.

    Attributes:
        release: Release service every document version is published through.
        removal: Removes a connection's documents, points and graph records.
        cleanup: Deletes the points and graph records of the documents the sink retires.
    """

    release: DocumentReleaseService
    removal: ConnectionRemovalService
    cleanup: ProjectionCleanupService


class _CanaryText:
    """Loader that serves one text as a raw text document.

    Args:
        name: Name of the document the text belongs to.
        text: The text to serve.
    """

    def __init__(self, name: str, text: str) -> None:
        self._name = name
        self._text = text

    def load(self, record: SourceRecord, /) -> RawDocument:
        """Return the text under the record's ID and locator."""
        return RawDocument(
            id=record.id,
            source=record.locator,
            content=self._text,
            content_type=_MEDIA_TYPE,
            metadata={"title": self._name},
        )


class ReleaseSourceSink(CanarySourceSink):
    """Canary sink over the control-plane repositories and the release service.

    A project's ID is its corpus key and a source's ID is ``canary_source_id`` of its key.
    A new document's superseded versions are released first, so the stores hold its
    retired version and its stale points, as a real source's history leaves them.
    Ingesting a document whose text is unchanged creates no version and embeds nothing.

    Args:
        stores: Stores of projects, connections, documents, grants and points.
        services: Release, removal and cleanup services.
        processing: Processing profile every document is published under.
        corpus: The definition whose test tenants the sink may touch.
    """

    def __init__(
        self,
        stores: ReleaseSinkStores,
        services: ReleaseSinkServices,
        *,
        processing: ProcessingProfile,
        corpus: CanaryCorpus = CANARY_CORPUS,
    ) -> None:
        self._stores = stores
        self._services = services
        self._processing = processing
        self._corpus = corpus

    async def sources(self, tenant_id: TenantId) -> tuple[SinkSource, ...]:
        """List every connection of the tenant, the ones the corpus does not name included."""
        require_test_tenant(tenant_id, self._corpus)
        connections = self._stores.connections
        held: list[Connection] = []
        cursor: str | None = None
        while True:
            page, cursor = await connections.list(tenant_ids=frozenset({tenant_id}), cursor=cursor)
            held.extend(page)
            if cursor is None:
                return tuple(_sink_source(connection) for connection in held)

    async def ensure_project(self, project: CanaryProject) -> ProjectId:
        """Create the project under its corpus key, unless the tenant already holds it."""
        require_test_tenant(project.tenant_id, self._corpus)
        project_id = canary_project_id(project.key)
        projects = self._stores.projects
        if await projects.get(project_id, tenant_ids=frozenset({project.tenant_id})) is None:
            await projects.create(
                Project(
                    id=project_id,
                    name=project.display_name,
                    collection=project_id,
                    tenant_id=project.tenant_id,
                )
            )
        return project_id

    async def ensure_source(self, source: CanarySource, *, tenant_id: TenantId) -> SinkSource:
        """Create the source's connection, unless its project already holds one.

        A project the tenant does not hold raises ``UnknownReferenceError``.
        """
        require_test_tenant(tenant_id, self._corpus)
        project_id = canary_project_id(source.project_key)
        if await self._stores.projects.get(project_id, tenant_ids=frozenset({tenant_id})) is None:
            raise UnknownReferenceError(
                "project not found in tenant", details={"field": "project_id"}
            )
        connections = self._stores.connections
        held = await connections.get(
            tenant_id=tenant_id, project_id=project_id, connection_id=source.key
        )
        if held is None:
            held, _ = await connections.put(
                Connection(
                    id=str(canary_source_id(source.key)),
                    tenant_id=tenant_id,
                    project_id=project_id,
                    connection_id=source.key,
                    source_key=default_source_key(project_id, source.key),
                    source_type=CANARY_SOURCE_TYPE,
                    name=source.key,
                ),
                create_only=True,
            )
        return _sink_source(held)

    async def remove_source(self, source: SinkSource, *, tenant_id: TenantId) -> None:
        """Purge the source's documents from every store, then delete its connection.

        Args:
            source: Source to remove, as ``sources`` or ``ensure_source`` returned it.
            tenant_id: Tenant that holds the source.

        Raises:
            HarborInUseError: A grant still names the source. ``details["grant_ids"]``
                lists the grants, and nothing is removed.
            HarborNotFoundError: The tenant holds no such source.
            ConnectionRemovalIncompleteError: A projection cleanup failed. The connection
                stays, and removing it again runs the failed cleanup before the purge.
        """
        require_test_tenant(tenant_id, self._corpus)
        grant_ids = await self._stores.grants.grants_naming(
            tenant_id, project_id=source.project_id, source_id=source.source_id
        )
        if grant_ids:
            raise HarborInUseError(
                "an access grant still names this source; revoke it first",
                details={"grant_ids": list(grant_ids)},
            )
        connection = await self._connection(source, tenant_id)
        await self._services.removal.remove(
            tenant_id=tenant_id, source_key=connection.source_key, purge=True
        )
        await self._stores.connections.delete(
            tenant_id=tenant_id,
            project_id=connection.project_id,
            connection_id=connection.connection_id,
        )

    async def ingest(
        self, source: SinkSource, documents: Sequence[CanaryDocument], *, tenant_id: TenantId
    ) -> None:
        """Release the documents into the source, then retire every other document of it.

        Provisions the tenant's evidence collection and registers the source scope first.
        Each version's source version is the SHA-256 of its text. Afterwards the source's
        active documents must be exactly ``documents``, each with points in this sink's
        vector store.

        Args:
            source: Source to ingest into.
            documents: Every document the source should hold.
            tenant_id: Tenant that holds the source.

        Raises:
            HarborNotFoundError: The tenant holds no such source.
            HarborError: A release neither published a version nor kept the active one, a
                retired document's cleanup failed, or the stores do not hold what was
                released, such as a kept version whose points are in another store. The
                message names the source key.
        """
        require_test_tenant(tenant_id, self._corpus)
        connection = await self._connection(source, tenant_id)
        scope = canary_source_scope_id(source.source_key)
        await self._services.release.provision(tenant_id=tenant_id)
        await self._stores.ingestion.source_scans.register_scope(
            tenant_id=tenant_id,
            source_scope_id=scope,
            connector_type=_CONNECTOR_TYPE.value,
            connection_id=connection.source_key,
            configuration_fingerprint=CONFIGURATION_FINGERPRINT,
        )
        labels = SourceLabels(tenant_id, source.project_id, source.source_id)
        released: dict[str, str] = {}
        for document in documents:
            for text in await self._texts(connection, document):
                request = self._request(connection, document, text=text, labels=labels)
                outcome = await self._services.release.release(
                    request, _CanaryText(document.name, text)
                )
                if not _published_or_kept(outcome):
                    raise HarborError(f"canary source {source.source_key} was not published")
                released[outcome.document_id] = str(outcome.document_version_id)
        await self._retire_unnamed(connection, set(released))
        await self._check_held(connection, released)

    async def _connection(self, source: SinkSource, tenant_id: TenantId) -> Connection:
        """Return the source's connection, or raise ``HarborNotFoundError``."""
        connection = await self._stores.connections.get(
            tenant_id=tenant_id, project_id=source.project_id, connection_id=source.source_key
        )
        if connection is None:
            raise HarborNotFoundError("not found")
        return connection

    async def _texts(self, connection: Connection, document: CanaryDocument) -> list[str]:
        """Return the texts to release: a new document's old versions, then its text."""
        document_id = DocumentIdentityBuilder().document_id(
            tenant_id=connection.tenant_id,
            connector_type=_CONNECTOR_TYPE,
            connection_id=connection.source_key,
            source_item_id=document.name,
        )
        versions = self._stores.ingestion.document_versions
        if await versions.active_snapshot(document_id) is not None:
            return [document.text]
        superseded = range(1, document.superseded_versions + 1)
        return [*(canary_superseded_text(document, number) for number in superseded), document.text]

    async def _retire_unnamed(self, connection: Connection, named: set[str]) -> None:
        """Retire each active document of the connection ``named`` lacks, then clean it.

        The cleanup deletes the retired versions' points and graph records. It runs for
        every document ``named`` lacks, retired ones included, so a cleanup an earlier
        ingest left failed runs again. A named document keeps its own stale points.
        """
        tenant_id = connection.tenant_id
        records = self._stores.ingestion.connection_records
        key = {"tenant_id": tenant_id, "connection_id": connection.source_key}
        for document_id in await records.active_document_ids(**key):
            if document_id not in named:
                await self._stores.ingestion.publisher.retire_removed(document_id=document_id)
        every_document = await records.document_ids(**key)
        unnamed = [document_id for document_id in every_document if document_id not in named]
        if not unnamed:
            return
        while True:
            batch = await self._services.cleanup.run_documents(
                tenant_id=tenant_id, document_ids=unnamed, limit=_CLEANUP_PAGE
            )
            if batch.failed:
                raise HarborError(
                    f"canary source {connection.connection_id} could not clean a retired document"
                )
            if batch.claimed == 0:
                return

    async def _check_held(self, connection: Connection, released: Mapping[str, str]) -> None:
        """Raise unless the active documents are exactly ``released``, each with points.

        Args:
            connection: The source's connection.
            released: The active version of each released document, by document ID.

        Raises:
            HarborError: Another document is active, or a version has no point in this
                sink's vector store.
        """
        key = connection.connection_id
        active = await self._stores.ingestion.connection_records.active_document_ids(
            tenant_id=connection.tenant_id, connection_id=connection.source_key
        )
        if set(active) != set(released):
            raise HarborError(f"canary source {key} does not hold exactly its documents")
        indexed = await self._indexed_versions(connection.tenant_id, set(released.values()))
        if indexed != set(released.values()):
            raise HarborError(f"canary source {key} has documents with no points in this store")

    async def _indexed_versions(self, tenant_id: str, versions: set[str]) -> set[str]:
        """Return which of ``versions`` have at least one point in the vector store."""
        if not versions:
            return set()
        filters = VectorFilter(
            must=[
                VectorFilterCondition(
                    field=_VERSION_FIELD, operator=FilterOperator.IN, value=sorted(versions)
                )
            ]
        )
        context = StorageOperationContext.system(tenant_id)
        found: set[str] = set()
        cursor: str | None = None
        while True:
            page = await self._stores.vectors.scan_records(
                EVIDENCE_INDEX, limit=_SCAN_PAGE, cursor=cursor, filters=filters, context=context
            )
            found.update(str(record.payload.get(_VERSION_FIELD)) for record in page.records)
            cursor = page.next_cursor
            if cursor is None:
                return found & versions

    def _request(
        self,
        connection: Connection,
        document: CanaryDocument,
        *,
        text: str,
        labels: SourceLabels,
    ) -> DocumentReleaseRequest:
        """Return the release request of one version of a document of the connection."""
        return DocumentReleaseRequest(
            tenant_id=connection.tenant_id,
            connector_name=connection.connection_id,
            source=SourceRecord(
                id=document.name,
                source_type=_MEDIA_TYPE,
                locator=f"https://docs.example.test/{connection.connection_id}/{document.name}",
            ),
            source_identity=SourceIdentity(
                tenant_id=connection.tenant_id,
                connector_type=_CONNECTOR_TYPE,
                connection_id=connection.source_key,
                source_item_id=document.name,
                source_scope_id=canary_source_scope_id(connection.connection_id),
            ),
            admission=AdmissionSnapshot(source_version=sha256(text.encode()).hexdigest()),
            processing=self._processing,
            labels=labels,
        )


def _sink_source(connection: Connection) -> SinkSource:
    """Return a connection as the sink source the reset sees: its key and access IDs."""
    return SinkSource(
        connection.connection_id, ProjectId(connection.project_id), SourceId(connection.id)
    )


def _published_or_kept(outcome: DocumentReleaseOutcome) -> bool:
    """Tell whether a release published a version or found the active one unchanged."""
    unchanged = outcome.decision is SourceAdmissionDecision.UNCHANGED
    return outcome.published or (unchanged and outcome.document_version_id is not None)
