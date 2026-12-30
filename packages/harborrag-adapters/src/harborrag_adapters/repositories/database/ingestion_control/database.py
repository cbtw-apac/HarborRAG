"""Postgres authority of ingestion and retrieval validation, with its repositories.

Every repository shares one connected client, and the database closes that client only
when it owns it.
"""

from __future__ import annotations

from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
from harborrag_core.storage import HealthStatus, RepositoryHealth, StorageFamily

from .connection_records import ConnectionRecordRepository
from .document_labels import SqlDocumentLabelReader
from .document_versions import DocumentVersionRepository
from .failures import FailureInboxRepository
from .publication import DocumentVersionPublisher
from .reindex import ReindexJobRepository
from .reliability import IngestionReliabilityRepository
from .retention import RetiredVersionRetentionRepository
from .schema import METADATA
from .source_scans import SourceScanRepository
from .summary_repository import SummaryRepository
from .task_events import TaskEventRepository
from .tasks import IngestionTaskRepository
from .topology import TopologyRepository
from .unresolved_relations import UnresolvedRelationRepository


class IngestionControlPlaneDatabase:
    """Own the Postgres authority used by ingestion and retrieval validation.

    Args:
        client: Client of the control-plane database.
        create_schema: Create the tables on ``connect``, for local development only.
        owns_client: Close ``client`` when this database closes.
        summaries_enabled: Let publication and topology builds write summaries.
    """

    def __init__(
        self,
        client: SQLAlchemyDBClient,
        *,
        create_schema: bool = False,
        owns_client: bool = True,
        summaries_enabled: bool = True,
    ) -> None:
        self._client = client
        self._create_schema = create_schema
        self._owns_client = owns_client
        self.source_scans = SourceScanRepository(client)
        self.document_versions = DocumentVersionRepository(client)
        self.label_reader = SqlDocumentLabelReader(client)
        self.publisher = DocumentVersionPublisher(client, summaries_enabled=summaries_enabled)
        self.reliability = IngestionReliabilityRepository(client)
        self.retention = RetiredVersionRetentionRepository(client)
        self.reindex = ReindexJobRepository(client)
        self.tasks = IngestionTaskRepository(client)
        self.connection_records = ConnectionRecordRepository(client)
        self.task_events = TaskEventRepository(client)
        self.failures = FailureInboxRepository(client)
        self.topology = TopologyRepository(client, summaries_enabled=summaries_enabled)
        self.summaries = SummaryRepository(client)
        self.unresolved_relations = UnresolvedRelationRepository(client)

    async def __aenter__(self) -> IngestionControlPlaneDatabase:
        """Connect and return this database."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object | None,
    ) -> None:
        """Close the database whatever the block raised."""
        del exc_type, exc, traceback
        await self.close()

    async def connect(self) -> None:
        """Connect the client, and create the tables when asked to."""
        await self._client.connect()
        if self._create_schema:
            await self.provision()

    async def provision(self) -> None:
        """Provision idempotent control-plane tables and constraints."""
        await self._client.create_schema(METADATA)

    async def close(self) -> None:
        """Close the client when this database owns it."""
        if self._owns_client:
            await self._client.close()

    async def health(self) -> RepositoryHealth:
        """Ping the database and report its health with the error class on failure."""
        try:
            await self._client.ping()
            status = HealthStatus.HEALTHY
            details: dict[str, object] = {}
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - health reports UNHEALTHY for any failure
            status = HealthStatus.UNHEALTHY
            details = {"error_type": type(exc).__name__}
        return RepositoryHealth(
            family=StorageFamily.DATABASE,
            backend=self._client.backend,
            instance_name="ingestion-control-plane",
            status=status,
            details=details,
        )
