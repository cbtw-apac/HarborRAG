"""Storage adapters: databases, object stores, the vector store and the graph.

Storage errors and the plugin types load eagerly. Every other name loads from
its defining module on first access, so importing this package needs neither
SQLAlchemy, Qdrant, FalkorDB nor S3. Runtime imports repositories only from
this package.

Start from: IngestionControlPlaneDatabase, IngestionArtifactLayout,
HarborVectorDBClient, FalkorKnowledgeGraphRepository, SqlPermissionReader.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

from harborrag_adapters._shared.telemetry import StorageTelemetryHook
from harborrag_adapters.repositories.errors import (
    HarborStorageAuthorizationError,
    HarborStorageConnectionError,
    HarborStorageError,
    HarborStorageRateLimitError,
    HarborStorageTimeoutError,
    HarborStorageValidationError,
    MigrationStoppedError,
    SchemaAheadOfBuildError,
)
from harborrag_adapters.repositories.plugin import (
    RepositoryConfig,
    RepositoryDependencies,
    RepositoryPlugin,
)

if TYPE_CHECKING:
    from harborrag_adapters.repositories.backends.sqlalchemy import SQLAlchemyDBClient
    from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
        SqlAccessAdminStore,
    )
    from harborrag_adapters.repositories.database.control_plane.access_reader_grants import (
        ACCESS_SEARCH_LOGIN,
        acl_tables_writable,
    )
    from harborrag_adapters.repositories.database.control_plane.config_store import SqlSettingsStore
    from harborrag_adapters.repositories.database.control_plane.config_store_feed import (
        PostgresSettingsChangeFeed,
    )
    from harborrag_adapters.repositories.database.control_plane.connections import (
        SqlConnectionRepository,
        SqlConnectionRevisionRepository,
    )
    from harborrag_adapters.repositories.database.control_plane.conversation import (
        SqlConversationMemoryRepository,
    )
    from harborrag_adapters.repositories.database.control_plane.engine import (
        create_access_engine,
        create_control_plane_engine,
        create_session_factory,
        is_memory_sqlite_url,
    )
    from harborrag_adapters.repositories.database.control_plane.graph_conflicts import (
        SqlGraphConflictRepository,
    )
    from harborrag_adapters.repositories.database.control_plane.hidden_rows import (
        count_hidden_rows,
    )
    from harborrag_adapters.repositories.database.control_plane.jobs import (
        SqlActivityRepository,
        SqlJobRepository,
    )
    from harborrag_adapters.repositories.database.control_plane.leases import SqlLeaseRepository
    from harborrag_adapters.repositories.database.control_plane.mcp_api_keys import SqlApiKeyManager
    from harborrag_adapters.repositories.database.control_plane.memory import SqlMemoryRepository
    from harborrag_adapters.repositories.database.control_plane.migrations import (
        current_revision,
        head_revision,
        includes_revision,
        run_migrations,
    )
    from harborrag_adapters.repositories.database.control_plane.model_catalog import (
        SqlTenantModelCatalog,
    )
    from harborrag_adapters.repositories.database.control_plane.pending_effects import (
        SqlPendingEffectRepository,
    )
    from harborrag_adapters.repositories.database.control_plane.permission_reader import (
        SqlPermissionReader,
    )
    from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
    from harborrag_adapters.repositories.database.control_plane.reader_grants import (
        MCP_READER_LOGIN,
        tables_beyond_reader_grants,
    )
    from harborrag_adapters.repositories.database.control_plane.schedules import (
        SqlScheduleRepository,
    )
    from harborrag_adapters.repositories.database.control_plane.schemas import (
        ProjectRow,
        SourceRow,
        TenantRow,
    )
    from harborrag_adapters.repositories.database.control_plane.schemas_access import (
        AclApiKeyRow,
        AclAuditLogRow,
        AclGrantRow,
        AclGroupMembershipRow,
        AclGroupRow,
        AclUserRow,
    )
    from harborrag_adapters.repositories.database.control_plane.secrets import SqlSecretsRepository
    from harborrag_adapters.repositories.database.control_plane.usage import SqlModelUsageRepository
    from harborrag_adapters.repositories.database.control_plane.workspace import (
        SqlMemberRepository,
        SqlProviderRepository,
        SqlSettingsRepository,
    )
    from harborrag_adapters.repositories.database.ingestion_control.connection_records import (
        UnfinishedCleanupError,
    )
    from harborrag_adapters.repositories.database.ingestion_control.database import (
        IngestionControlPlaneDatabase,
    )
    from harborrag_adapters.repositories.database.ingestion_control.retention import PurgeClaim
    from harborrag_adapters.repositories.database.ingestion_control.schema import (
        DOCUMENT_FAILURES,
        DOCUMENT_VERSIONS,
        DOCUMENTS,
        PROJECTION_CLEANUP_JOBS,
        PROJECTION_MANIFESTS,
        SOURCE_SCOPES,
    )
    from harborrag_adapters.repositories.database.ingestion_control.source_freshness import (
        SqlSourceFreshnessReader,
    )
    from harborrag_adapters.repositories.database.ingestion_control.summary_schema import (
        SUMMARY_SCOPES,
    )
    from harborrag_adapters.repositories.database.ingestion_control.tenant_directory import (
        SqlTenantDirectory,
    )
    from harborrag_adapters.repositories.database.ingestion_control.unresolved_relations import (
        UnresolvedSourceRelation,
    )
    from harborrag_adapters.repositories.graph.falkordb.config import FalkorDBGraphConfig
    from harborrag_adapters.repositories.graph.falkordb.knowledge import (
        FalkorKnowledgeGraphRepository,
    )
    from harborrag_adapters.repositories.graph.falkordb.topology import FalkorTopologyRepository
    from harborrag_adapters.repositories.object_store.canonical_artifacts import (
        CanonicalDocumentArtifactRepository,
        ProjectionArtifactRepository,
    )
    from harborrag_adapters.repositories.object_store.chunk_artifacts import (
        ChunkArtifactReader,
        ChunkArtifactWriter,
    )
    from harborrag_adapters.repositories.object_store.comment_artifacts import (
        CanonicalCommentArtifactRepository,
    )
    from harborrag_adapters.repositories.object_store.filesystem.config import (
        FilesystemObjectStoreConfig,
    )
    from harborrag_adapters.repositories.object_store.filesystem.repository import (
        FilesystemObjectStore,
    )
    from harborrag_adapters.repositories.object_store.ingestion_artifacts import (
        ARTIFACT_BUCKET,
        RAW_BUCKET,
        ImmutableArtifact,
        ImmutableArtifactReader,
        ImmutableArtifactWriter,
        IngestionArtifactLayout,
    )
    from harborrag_adapters.repositories.object_store.memory.repository import MemoryObjectStore
    from harborrag_adapters.repositories.object_store.raw_artifacts import (
        RawDocumentArtifactRepository,
    )
    from harborrag_adapters.repositories.object_store.s3.config import S3ObjectStoreConfig
    from harborrag_adapters.repositories.object_store.s3.repository import S3ObjectStore
    from harborrag_adapters.repositories.object_store.table_artifacts import (
        CanonicalTableArtifactRepository,
    )
    from harborrag_adapters.repositories.tool_audit import JsonlToolExecutionAudit
    from harborrag_adapters.repositories.vector.client import HarborVectorDBClient
    from harborrag_adapters.repositories.vector.qdrant.client import QdrantDBClient
    from harborrag_adapters.repositories.vector.qdrant.config import (
        QdrantDeployment,
        QdrantVectorConfig,
    )
    from harborrag_adapters.repositories.vector.qdrant.repository import QdrantVectorRepository

__all__ = [
    "ACCESS_SEARCH_LOGIN",
    "ARTIFACT_BUCKET",
    "AclApiKeyRow",
    "AclAuditLogRow",
    "AclGrantRow",
    "AclGroupMembershipRow",
    "AclGroupRow",
    "AclUserRow",
    "CanonicalCommentArtifactRepository",
    "CanonicalDocumentArtifactRepository",
    "CanonicalTableArtifactRepository",
    "ChunkArtifactReader",
    "ChunkArtifactWriter",
    "DOCUMENTS",
    "DOCUMENT_FAILURES",
    "DOCUMENT_VERSIONS",
    "FalkorDBGraphConfig",
    "FalkorKnowledgeGraphRepository",
    "FalkorTopologyRepository",
    "FilesystemObjectStore",
    "FilesystemObjectStoreConfig",
    "HarborStorageAuthorizationError",
    "HarborStorageConnectionError",
    "HarborStorageError",
    "HarborStorageRateLimitError",
    "HarborStorageTimeoutError",
    "HarborStorageValidationError",
    "HarborVectorDBClient",
    "ImmutableArtifact",
    "ImmutableArtifactReader",
    "ImmutableArtifactWriter",
    "IngestionArtifactLayout",
    "IngestionControlPlaneDatabase",
    "JsonlToolExecutionAudit",
    "MCP_READER_LOGIN",
    "MemoryObjectStore",
    "MigrationStoppedError",
    "PROJECTION_CLEANUP_JOBS",
    "PROJECTION_MANIFESTS",
    "PostgresSettingsChangeFeed",
    "ProjectRow",
    "ProjectionArtifactRepository",
    "PurgeClaim",
    "QdrantDBClient",
    "QdrantDeployment",
    "QdrantVectorConfig",
    "QdrantVectorRepository",
    "RAW_BUCKET",
    "RawDocumentArtifactRepository",
    "RepositoryConfig",
    "RepositoryDependencies",
    "RepositoryPlugin",
    "S3ObjectStore",
    "S3ObjectStoreConfig",
    "SOURCE_SCOPES",
    "SQLAlchemyDBClient",
    "SUMMARY_SCOPES",
    "SchemaAheadOfBuildError",
    "SourceRow",
    "SqlAccessAdminStore",
    "SqlActivityRepository",
    "SqlApiKeyManager",
    "SqlConnectionRepository",
    "SqlConnectionRevisionRepository",
    "SqlConversationMemoryRepository",
    "SqlGraphConflictRepository",
    "SqlJobRepository",
    "SqlLeaseRepository",
    "SqlMemberRepository",
    "SqlMemoryRepository",
    "SqlModelUsageRepository",
    "SqlPendingEffectRepository",
    "SqlPermissionReader",
    "SqlProjectRepository",
    "SqlProviderRepository",
    "SqlScheduleRepository",
    "SqlSecretsRepository",
    "SqlSettingsRepository",
    "SqlSettingsStore",
    "SqlSourceFreshnessReader",
    "SqlTenantDirectory",
    "SqlTenantModelCatalog",
    "StorageTelemetryHook",
    "TenantRow",
    "UnfinishedCleanupError",
    "UnresolvedSourceRelation",
    "acl_tables_writable",
    "count_hidden_rows",
    "create_access_engine",
    "create_control_plane_engine",
    "create_session_factory",
    "current_revision",
    "head_revision",
    "includes_revision",
    "is_memory_sqlite_url",
    "run_migrations",
    "tables_beyond_reader_grants",
]

_EXPORT_MODULES = {
    "ACCESS_SEARCH_LOGIN": "harborrag_adapters.repositories.database.control_plane.access_reader_grants",
    "ARTIFACT_BUCKET": "harborrag_adapters.repositories.object_store.ingestion_artifacts",
    "AclApiKeyRow": "harborrag_adapters.repositories.database.control_plane.schemas_access",
    "AclAuditLogRow": "harborrag_adapters.repositories.database.control_plane.schemas_access",
    "AclGrantRow": "harborrag_adapters.repositories.database.control_plane.schemas_access",
    "AclGroupMembershipRow": "harborrag_adapters.repositories.database.control_plane.schemas_access",
    "AclGroupRow": "harborrag_adapters.repositories.database.control_plane.schemas_access",
    "AclUserRow": "harborrag_adapters.repositories.database.control_plane.schemas_access",
    "CanonicalCommentArtifactRepository": "harborrag_adapters.repositories.object_store.comment_artifacts",
    "CanonicalDocumentArtifactRepository": "harborrag_adapters.repositories.object_store.canonical_artifacts",
    "CanonicalTableArtifactRepository": "harborrag_adapters.repositories.object_store.table_artifacts",
    "ChunkArtifactReader": "harborrag_adapters.repositories.object_store.chunk_artifacts",
    "ChunkArtifactWriter": "harborrag_adapters.repositories.object_store.chunk_artifacts",
    "DOCUMENTS": "harborrag_adapters.repositories.database.ingestion_control.schema",
    "DOCUMENT_FAILURES": "harborrag_adapters.repositories.database.ingestion_control.schema",
    "DOCUMENT_VERSIONS": "harborrag_adapters.repositories.database.ingestion_control.schema",
    "FalkorDBGraphConfig": "harborrag_adapters.repositories.graph.falkordb.config",
    "FalkorKnowledgeGraphRepository": "harborrag_adapters.repositories.graph.falkordb.knowledge",
    "FalkorTopologyRepository": "harborrag_adapters.repositories.graph.falkordb.topology",
    "FilesystemObjectStore": "harborrag_adapters.repositories.object_store.filesystem.repository",
    "FilesystemObjectStoreConfig": "harborrag_adapters.repositories.object_store.filesystem.config",
    "HarborVectorDBClient": "harborrag_adapters.repositories.vector.client",
    "ImmutableArtifact": "harborrag_adapters.repositories.object_store.ingestion_artifacts",
    "ImmutableArtifactReader": "harborrag_adapters.repositories.object_store.ingestion_artifacts",
    "ImmutableArtifactWriter": "harborrag_adapters.repositories.object_store.ingestion_artifacts",
    "IngestionArtifactLayout": "harborrag_adapters.repositories.object_store.ingestion_artifacts",
    "IngestionControlPlaneDatabase": "harborrag_adapters.repositories.database.ingestion_control.database",
    "JsonlToolExecutionAudit": "harborrag_adapters.repositories.tool_audit",
    "MCP_READER_LOGIN": "harborrag_adapters.repositories.database.control_plane.reader_grants",
    "MemoryObjectStore": "harborrag_adapters.repositories.object_store.memory.repository",
    "PROJECTION_CLEANUP_JOBS": "harborrag_adapters.repositories.database.ingestion_control.schema",
    "PROJECTION_MANIFESTS": "harborrag_adapters.repositories.database.ingestion_control.schema",
    "PostgresSettingsChangeFeed": "harborrag_adapters.repositories.database.control_plane.config_store_feed",
    "ProjectRow": "harborrag_adapters.repositories.database.control_plane.schemas",
    "ProjectionArtifactRepository": "harborrag_adapters.repositories.object_store.canonical_artifacts",
    "PurgeClaim": "harborrag_adapters.repositories.database.ingestion_control.retention",
    "QdrantDBClient": "harborrag_adapters.repositories.vector.qdrant.client",
    "QdrantDeployment": "harborrag_adapters.repositories.vector.qdrant.config",
    "QdrantVectorConfig": "harborrag_adapters.repositories.vector.qdrant.config",
    "QdrantVectorRepository": "harborrag_adapters.repositories.vector.qdrant.repository",
    "RAW_BUCKET": "harborrag_adapters.repositories.object_store.ingestion_artifacts",
    "RawDocumentArtifactRepository": "harborrag_adapters.repositories.object_store.raw_artifacts",
    "S3ObjectStore": "harborrag_adapters.repositories.object_store.s3.repository",
    "S3ObjectStoreConfig": "harborrag_adapters.repositories.object_store.s3.config",
    "SOURCE_SCOPES": "harborrag_adapters.repositories.database.ingestion_control.schema",
    "SQLAlchemyDBClient": "harborrag_adapters.repositories.backends.sqlalchemy",
    "SUMMARY_SCOPES": "harborrag_adapters.repositories.database.ingestion_control.summary_schema",
    "SourceRow": "harborrag_adapters.repositories.database.control_plane.schemas",
    "SqlAccessAdminStore": "harborrag_adapters.repositories.database.control_plane.access_admin_store",
    "SqlActivityRepository": "harborrag_adapters.repositories.database.control_plane.jobs",
    "SqlApiKeyManager": "harborrag_adapters.repositories.database.control_plane.mcp_api_keys",
    "SqlConnectionRepository": "harborrag_adapters.repositories.database.control_plane.connections",
    "SqlConnectionRevisionRepository": "harborrag_adapters.repositories.database.control_plane.connections",
    "SqlConversationMemoryRepository": "harborrag_adapters.repositories.database.control_plane.conversation",
    "SqlGraphConflictRepository": "harborrag_adapters.repositories.database.control_plane.graph_conflicts",
    "SqlJobRepository": "harborrag_adapters.repositories.database.control_plane.jobs",
    "SqlLeaseRepository": "harborrag_adapters.repositories.database.control_plane.leases",
    "SqlMemberRepository": "harborrag_adapters.repositories.database.control_plane.workspace",
    "SqlMemoryRepository": "harborrag_adapters.repositories.database.control_plane.memory",
    "SqlModelUsageRepository": "harborrag_adapters.repositories.database.control_plane.usage",
    "SqlPendingEffectRepository": "harborrag_adapters.repositories.database.control_plane.pending_effects",
    "SqlPermissionReader": "harborrag_adapters.repositories.database.control_plane.permission_reader",
    "SqlProjectRepository": "harborrag_adapters.repositories.database.control_plane.projects",
    "SqlProviderRepository": "harborrag_adapters.repositories.database.control_plane.workspace",
    "SqlScheduleRepository": "harborrag_adapters.repositories.database.control_plane.schedules",
    "SqlSecretsRepository": "harborrag_adapters.repositories.database.control_plane.secrets",
    "SqlSettingsRepository": "harborrag_adapters.repositories.database.control_plane.workspace",
    "SqlSettingsStore": "harborrag_adapters.repositories.database.control_plane.config_store",
    "SqlSourceFreshnessReader": "harborrag_adapters.repositories.database.ingestion_control.source_freshness",
    "SqlTenantDirectory": "harborrag_adapters.repositories.database.ingestion_control.tenant_directory",
    "SqlTenantModelCatalog": "harborrag_adapters.repositories.database.control_plane.model_catalog",
    "TenantRow": "harborrag_adapters.repositories.database.control_plane.schemas",
    "UnfinishedCleanupError": "harborrag_adapters.repositories.database.ingestion_control.connection_records",
    "UnresolvedSourceRelation": "harborrag_adapters.repositories.database.ingestion_control.unresolved_relations",
    "acl_tables_writable": "harborrag_adapters.repositories.database.control_plane.access_reader_grants",
    "count_hidden_rows": "harborrag_adapters.repositories.database.control_plane.hidden_rows",
    "create_access_engine": "harborrag_adapters.repositories.database.control_plane.engine",
    "create_control_plane_engine": "harborrag_adapters.repositories.database.control_plane.engine",
    "create_session_factory": "harborrag_adapters.repositories.database.control_plane.engine",
    "current_revision": "harborrag_adapters.repositories.database.control_plane.migrations",
    "head_revision": "harborrag_adapters.repositories.database.control_plane.migrations",
    "includes_revision": "harborrag_adapters.repositories.database.control_plane.migrations",
    "is_memory_sqlite_url": "harborrag_adapters.repositories.database.control_plane.engine",
    "run_migrations": "harborrag_adapters.repositories.database.control_plane.migrations",
    "tables_beyond_reader_grants": "harborrag_adapters.repositories.database.control_plane.reader_grants",
}


def __getattr__(name: str) -> object:
    """Import a lazily exported name from its defining module.

    The value is read on every access and never cached here, so a patched
    defining module stays visible to callers that import inside a function.
    """
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_name), name)


def __dir__() -> list[str]:
    """Include lazy exports in interactive discovery."""
    return sorted(set(globals()) | set(__all__))
