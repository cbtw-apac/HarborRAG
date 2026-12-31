"""Connectors that pull documents from source systems, and their registry.

Importing this package registers the five providers. Runtime imports
connectors only from this package.

Start from: connector_registry, HarborConnector.
"""

from harborrag_adapters.connectors.atlassian.query import is_cloud_hostname
from harborrag_adapters.connectors.base import BaseConnector
from harborrag_adapters.connectors.confluence import (
    ConfluenceConnector,
    ConfluenceDeploymentType,
    ConfluenceDocumentTransform,
    ConfluenceSpaceConfig,
)
from harborrag_adapters.connectors.descriptors import (
    ConnectorDocumentDescriptor,
)
from harborrag_adapters.connectors.document_transform import (
    ConnectorDocumentTransform,
    ConnectorDocumentTransformFactory,
)
from harborrag_adapters.connectors.exceptions import ConnectorNotFoundError, RateLimitError
from harborrag_adapters.connectors.file_filters import normalize_extension
from harborrag_adapters.connectors.github import (
    GitHubConnector,
    GitHubRepositoryConfig,
)
from harborrag_adapters.connectors.harbor_connector import HarborConnector
from harborrag_adapters.connectors.jira import (
    JiraConnector,
    JiraDeploymentType,
    JiraDocumentTransform,
    JiraProjectConfig,
)
from harborrag_adapters.connectors.jira.content import field_key
from harborrag_adapters.connectors.jira.query import narrow_jql
from harborrag_adapters.connectors.local import (
    LocalDocumentTransform,
    LocalFileConfig,
    LocalFileConnector,
)
from harborrag_adapters.connectors.local.filters import LOCAL_QUERY_FILTER_KEYS
from harborrag_adapters.connectors.policies.network import (
    BlockedDestinationError,
    DestinationPolicy,
    ResponseObservation,
)
from harborrag_adapters.connectors.rate_limiting import (
    ConnectorRateLimiter,
    LocalIntervalRateLimiter,
    RateLimitScope,
    RedisTokenBucketRateLimiter,
)
from harborrag_adapters.connectors.registry import (
    ConnectorProviderDefinition,
    connector_registry,
)
from harborrag_adapters.connectors.sharepoint import (
    SharePointConnector,
    SharePointSiteConfig,
)
from harborrag_adapters.connectors.sharepoint.delegated import require_plain_id

__all__ = [
    "BaseConnector",
    "BlockedDestinationError",
    "ConfluenceConnector",
    "ConfluenceDeploymentType",
    "ConfluenceDocumentTransform",
    "ConfluenceSpaceConfig",
    "ConnectorDocumentDescriptor",
    "ConnectorDocumentTransform",
    "ConnectorDocumentTransformFactory",
    "ConnectorNotFoundError",
    "ConnectorProviderDefinition",
    "ConnectorRateLimiter",
    "DestinationPolicy",
    "GitHubConnector",
    "GitHubRepositoryConfig",
    "HarborConnector",
    "JiraConnector",
    "JiraDeploymentType",
    "JiraDocumentTransform",
    "JiraProjectConfig",
    "LOCAL_QUERY_FILTER_KEYS",
    "LocalDocumentTransform",
    "LocalFileConfig",
    "LocalFileConnector",
    "LocalIntervalRateLimiter",
    "RateLimitError",
    "RateLimitScope",
    "RedisTokenBucketRateLimiter",
    "ResponseObservation",
    "SharePointConnector",
    "SharePointSiteConfig",
    "connector_registry",
    "field_key",
    "is_cloud_hostname",
    "narrow_jql",
    "normalize_extension",
    "require_plain_id",
]

connector_registry.register_provider(
    ConnectorProviderDefinition(
        "confluence",
        ConfluenceConnector,
        aliases=("confluence_cloud", "confluence_datacenter"),
        config_factory=ConfluenceSpaceConfig,
        constructor_dependencies={
            "parser": "attachment_parser",
            "rate_limiter": "rate_limiter",
            "destination_policy": "destination_policy",
        },
        document_kind="page",
        document_transform_factory=ConfluenceDocumentTransform,
    )
)
connector_registry.register_provider(
    ConnectorProviderDefinition(
        "github",
        GitHubConnector,
        aliases=("github_repo", "github_repository"),
        config_factory=GitHubRepositoryConfig,
        constructor_dependencies={"destination_policy": "destination_policy"},
        document_kind="file",
    )
)
connector_registry.register_provider(
    ConnectorProviderDefinition(
        "jira",
        JiraConnector,
        aliases=("jira_cloud", "jira_datacenter"),
        config_factory=JiraProjectConfig,
        constructor_dependencies={
            "parser": "attachment_parser",
            "rate_limiter": "rate_limiter",
            "destination_policy": "destination_policy",
        },
        document_kind="issue",
        document_transform_factory=JiraDocumentTransform,
    )
)
connector_registry.register_provider(
    ConnectorProviderDefinition(
        "local",
        LocalFileConnector,
        aliases=("filesystem", "files", "local_files"),
        config_factory=LocalFileConfig,
        config_path_fields=("source_path",),
        document_kind="file",
        document_transform_factory=LocalDocumentTransform,
    )
)
connector_registry.register_provider(
    ConnectorProviderDefinition(
        "sharepoint",
        SharePointConnector,
        aliases=("microsoft_sharepoint", "sharepoint_online"),
        config_factory=SharePointSiteConfig,
        constructor_dependencies={
            "rate_limiter": "rate_limiter",
            "destination_policy": "destination_policy",
        },
        document_kind="file",
    )
)
