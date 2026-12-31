"""Build connectors from stored connections, per ingestion run, and resolve their labels.

``build_connector`` is the one place a connector is constructed, shared by the workers and
the connection test. Secrets are resolved inside the activity, from the run's snapshot. A
run's access labels are resolved before its snapshot is saved, so an unmapped connection
leaves nothing behind.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from inspect import Parameter, signature
from typing import Any
from weakref import WeakValueDictionary

from harborrag_adapters.connectors.file_filters import normalize_extension
from harborrag_adapters.connectors.harbor_connector import HarborConnector
from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_adapters.connectors.rate_limiting import ConnectorRateLimiter
from harborrag_adapters.connectors.registry import connector_registry
from harborrag_adapters.parsers import HarborParserRegistry
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborValidationError,
    MappingGap,
    SourceMappingError,
)
from harborrag_core.domain.connection import REMOVED_STATUSES, Connection
from harborrag_core.domain.connection_snapshot import ConnectionSnapshot
from harborrag_core.ingestion.errors import SourceAuthenticationError, SourceAuthorizationError
from harborrag_core.ingestion.label_rules import source_labels_for
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.run_contracts import RunSettings
from harborrag_core.observability.log_events import FailureKind, log_event, log_failure
from harborrag_core.ports.control_plane import (
    ConnectionRepositoryPort,
    ConnectionRevisionRepositoryPort,
    ProjectRepositoryPort,
)
from harborrag_runtime.config.connectors.models import (
    ConnectorConfigBuilder,
    SourceTypeSpec,
    source_types,
)
from harborrag_runtime.config.errors import ConnectorConfigurationError
from harborrag_runtime.config_store.run_settings import RunSettingsResolver
from harborrag_runtime.connections.secrets import EnvSecretUnavailableError, SecretResolver

logger = logging.getLogger("harborrag.runtime.ingestion.connections")

DEFAULT_POOL_CAPACITY = 32
_BYTES_PER_MB = 1024 * 1024


class ConnectionNotFoundError(HarborValidationError):
    """An ingestion names a connection that does not exist in the tenant."""

    error_code = "reference_not_found"


class ConnectionUnavailableError(HarborConflictError):
    """The connection or its project is in a state that does not allow the request."""

    error_code = "invalid_state"


def being_deleted(connection: Connection) -> ConnectionUnavailableError:
    """Return the refusal of a request that the connection's removal rules out."""
    return ConnectionUnavailableError(f"connection {connection.ref!r} is being deleted")


def refuse_if_deleting(connection: Connection) -> None:
    """Refuse a request for a connection that is being deleted.

    Args:
        connection: The stored connection the request names.

    Raises:
        ConnectionUnavailableError: The connection is being deleted.
    """
    if connection.status == "deleting":
        raise being_deleted(connection)


class SourceLabelResolver:
    """Map a live connection to the tenant, project and source labels of its documents.

    A connection that is being deleted, or was deleted, maps to no labels.

    Args:
        connections: Stored connections, looked up by source key.
        projects: Stored projects. They are read across tenants, so a project of another
            tenant is told apart from a missing one.
    """

    def __init__(
        self, connections: ConnectionRepositoryPort, projects: ProjectRepositoryPort
    ) -> None:
        self._connections = connections
        self._projects = projects

    async def labels_for(self, connection: Connection) -> SourceLabels:
        """Return the labels of an already loaded connection.

        Args:
            connection: Connection whose documents are labelled.

        Returns:
            The connection's tenant, its ``projects.id`` and its ``sources.id``.

        Raises:
            SourceMappingError: The connection is being deleted or deleted, or its
                project is missing, not its own or in another tenant.
        """
        if connection.status in REMOVED_STATUSES:
            raise SourceMappingError(MappingGap.SOURCE_MISSING)
        project = await self._projects.get(connection.project_id, tenant_ids=None)
        return source_labels_for(connection, project)

    async def resolve(self, *, tenant_id: str, source_key: str) -> SourceLabels:
        """Return the labels of the live connection a source key names in a tenant.

        Args:
            tenant_id: Tenant of the run.
            source_key: Key ingestion addresses the connection by.

        Returns:
            The connection's labels.

        Raises:
            SourceMappingError: No live connection of the tenant holds the key, or
                ``labels_for`` refuses the one that does.
        """
        connection = await self._connections.get_by_source_key(
            tenant_id=tenant_id, source_key=source_key
        )
        if connection is None or connection.tenant_id != tenant_id:
            raise SourceMappingError(MappingGap.SOURCE_MISSING)
        return await self.labels_for(connection)


@dataclass(frozen=True, slots=True)
class ResolvedConnection:
    """A validated connection and the snapshot a run starts from.

    Attributes:
        snapshot: The saved, secret-free snapshot the run builds its connector from.
        spec: The connection's source type.
        labels: Access labels every document of the run carries.
        run_settings: The run's pinned settings, when a resolver supplied them.
    """

    snapshot: ConnectionSnapshot
    spec: SourceTypeSpec
    labels: SourceLabels
    run_settings: RunSettings | None = None

    @property
    def fingerprint(self) -> str:
        """Content fingerprint every activity of the run checks against."""
        return self.snapshot.fingerprint

    @property
    def provider(self) -> str:
        """Connector provider name, also the run's ``connector_type``."""
        return self.spec.provider

    def query_filters(self) -> dict[str, Any]:
        """Return the config values the run's query filters carry, such as Jira ``jql``."""
        return self.spec.query_filters(self.snapshot.config)

    def include_attachments(self) -> bool:
        """Return whether the connection allows attachments.

        Unset, it takes the connector factory's default, or ``True`` when the factory has none.
        """
        if "include_attachments" in self.snapshot.config:
            return bool(self.snapshot.config["include_attachments"])
        parameter = signature(source_types.provider_factory(self.spec.source_type)).parameters.get(
            "include_attachments"
        )
        if parameter is None or parameter.default is Parameter.empty:
            return True
        return bool(parameter.default)


class ConnectionResolver:
    """Turn a stored connection into the snapshot one ingestion run uses.

    Args:
        connections: Stored connections, looked up by source key.
        revisions: Store of the snapshots runs start from.
        labels: Resolver of the access labels a run carries.
        run_settings: Resolver of the settings a run pins; without it, runs pin none.
    """

    def __init__(
        self,
        connections: ConnectionRepositoryPort,
        revisions: ConnectionRevisionRepositoryPort,
        *,
        labels: SourceLabelResolver,
        run_settings: RunSettingsResolver | None = None,
    ) -> None:
        """Use the supplied repositories to capture each run's configuration."""
        self._connections = connections
        self._revisions = revisions
        self._labels = labels
        self._run_settings = run_settings

    async def resolve(self, *, tenant_id: str, source_key: str) -> ResolvedConnection:
        """Load, validate and snapshot the connection a run will use.

        Args:
            tenant_id: Tenant that owns the connection.
            source_key: Key ingestion addresses the connection by.

        Returns:
            The validated connection, its labels and its saved snapshot.

        Raises:
            ConnectionNotFoundError: No such connection in the tenant, including a row of
                another tenant that the store returned.
            ConnectionUnavailableError: The connection is being deleted.
            SourceMappingError: The connection maps to no project of its tenant.
            ConnectionValidationError: Its stored values fail its source type schema.
        """
        connection = await self._connections.get_by_source_key(
            tenant_id=tenant_id, source_key=source_key
        )
        if connection is None or connection.tenant_id != tenant_id:
            raise ConnectionNotFoundError(f"connection {source_key!r} does not exist")
        return await self.resolve_connection(connection)

    async def resolve_connection(self, connection: Connection) -> ResolvedConnection:
        """Validate, label and snapshot an already loaded connection, pinning its run settings.

        The labels are resolved before the snapshot is saved, so a connection that maps
        to no labels saves nothing.

        Args:
            connection: The stored connection a run will use.

        Returns:
            The validated connection, its labels and its saved snapshot.

        Raises:
            ConnectionUnavailableError: The connection is being deleted.
            SourceMappingError: The connection is deleted or maps to no project of its
                tenant.
            ConnectionValidationError: Its stored values fail its source type schema.
        """
        refuse_if_deleting(connection)
        labels = await self._labels.labels_for(connection)
        spec = source_types.get(connection.source_type)
        validated = spec.validate(connection.credentials, connection.config, connection.tuning)
        # TODO: merge tenant- and project-level connectors.<source_type>.* settings below these.
        snapshot = ConnectionSnapshot(
            tenant_id=connection.tenant_id,
            source_key=connection.source_key,
            source_type=spec.source_type,
            credentials=validated.credentials,
            config=validated.config,
            tuning=validated.tuning,
        )
        await self._revisions.save(snapshot)
        run_settings = (
            await self._run_settings.for_connection(
                tenant_id=connection.tenant_id,
                project_id=connection.project_id,
                connection_id=connection.connection_id,
            )
            if self._run_settings is not None
            else None
        )
        return ResolvedConnection(
            snapshot=snapshot, spec=spec, labels=labels, run_settings=run_settings
        )


def build_connector(  # noqa: PLR0913 - the parts of one connection, plus the run's pinned settings
    snapshot: ConnectionSnapshot,
    secret_values: Mapping[str, str],
    *,
    parser: HarborParserRegistry | None = None,
    rate_limiter: ConnectorRateLimiter | None = None,
    destination_policy: DestinationPolicy | None = None,
    run_settings: RunSettings | None = None,
) -> HarborConnector:
    """Construct the connector a snapshot describes.

    Args:
        snapshot: The run's connection snapshot.
        secret_values: Plaintext for each credential field held as a reference.
        parser: Attachment parser; connectors that accept one run without it otherwise.
        rate_limiter: Shared limiter for connectors that use one.
        destination_policy: Hosts connectors may reach beyond public addresses; without
            one, connectors reach public addresses only.
        run_settings: The run's pinned settings; its ``capture.*`` overrides narrow the
            connection's own size/extension ceiling.

    Returns:
        A ready-to-connect connector facade.

    Raises:
        ConnectorConfigurationError: The values are rejected or allow unparseable files,
            or ``capture.file_types`` shares no extension with them.
        ConnectionValidationError: A secret reference has no resolved value.
    """
    return build_connector_from_parts(
        snapshot.source_type,
        tenant_id=snapshot.tenant_id,
        credentials=snapshot.credentials,
        config=snapshot.config,
        tuning=snapshot.tuning,
        secret_values=secret_values,
        parser=parser,
        rate_limiter=rate_limiter,
        destination_policy=destination_policy,
        run_settings=run_settings,
    )


def build_connector_from_parts(  # noqa: PLR0913 - the parts of one connection
    source_type: str,
    *,
    tenant_id: str,
    credentials: Mapping[str, Any],
    config: Mapping[str, Any],
    tuning: Mapping[str, Any],
    secret_values: Mapping[str, str],
    parser: HarborParserRegistry | None = None,
    rate_limiter: ConnectorRateLimiter | None = None,
    destination_policy: DestinationPolicy | None = None,
    run_settings: RunSettings | None = None,
) -> HarborConnector:
    """Construct a connector from validated parts; credentials may hold raw values.

    The connection test uses this for form values that were never saved. Without a
    ``destination_policy`` the connector reaches public addresses only.
    """
    spec = source_types.get(source_type)
    refused = spec.policy_issues(config)
    if refused:
        raise ConnectorConfigurationError(
            "; ".join(f"{issue.field}: {issue.issue}" for issue in refused)
        )
    config_object = (
        ConnectorConfigBuilder.for_source_type(spec.source_type)
        .credentials(credentials)
        .config(config)
        .tuning(tuning)
        .secret_values(secret_values)
        .tenant(tenant_id)
        .build()
    )
    _narrow_capture_limits(config_object, run_settings)
    if parser is not None:
        _require_parseable_extensions(spec.source_type, config, parser)
    available: dict[str, object | None] = {
        "attachment_parser": parser,
        "rate_limiter": rate_limiter,
        "destination_policy": destination_policy,
    }
    definition = connector_registry.get_definition(spec.provider)
    kwargs = {
        argument: available[dependency]
        for argument, dependency in definition.constructor_dependencies.items()
        if available.get(dependency) is not None
    }
    return HarborConnector(spec.provider, config=config_object, **kwargs)


_CAPTURE_SIZE_FIELDS = ("max_file_size_bytes", "max_attachment_size_bytes")


def _narrow_capture_limits(config_object: object, run_settings: RunSettings | None) -> None:
    """Narrow a connector's own size/extension ceiling with the run's pinned capture settings.

    The connection's stored config is a ceiling a run can only narrow, the same
    rule ``_effective_query`` applies to query filters: ``capture.max_document_mb``/
    ``capture.file_types`` can lower it further, never raise it past what the
    connection itself configures.

    Args:
        config_object: The connector config, changed in place.
        run_settings: The run's pinned settings; ``None`` leaves the config as is.

    Raises:
        ConnectorConfigurationError: ``capture.file_types`` shares no extension with
            the connection's own list. An empty list would keep every extension, so
            the run fails instead.
    """
    if run_settings is None:
        return
    if run_settings.max_document_mb is not None:
        override_bytes = run_settings.max_document_mb * _BYTES_PER_MB
        for field_name in _CAPTURE_SIZE_FIELDS:
            if hasattr(config_object, field_name):
                current = getattr(config_object, field_name)
                setattr(
                    config_object,
                    field_name,
                    override_bytes if current is None else min(current, override_bytes),
                )
    if run_settings.file_types is not None and hasattr(config_object, "allowed_extensions"):
        allowed = {normalize_extension(extension) for extension in run_settings.file_types}
        current_extensions = config_object.allowed_extensions
        narrowed = set(current_extensions) & allowed if current_extensions else allowed
        if not narrowed:
            raise ConnectorConfigurationError(
                "capture.file_types shares no extension with the connection's allowed_extensions"
            )
        config_object.allowed_extensions = (
            type(current_extensions)(narrowed) if current_extensions is not None else narrowed
        )


def _require_parseable_extensions(
    source_type: str, config: Mapping[str, Any], parser: HarborParserRegistry
) -> None:
    """Reject an ``allowed_extensions`` entry that no parser family can read."""
    allowed = config.get("allowed_extensions") or ()
    unsupported = sorted(
        {
            normalize_extension(str(extension))
            for extension in allowed
            if not parser.supports_extension(str(extension))
        }
    )
    if unsupported:
        raise ConnectorConfigurationError(
            f"The {source_type} connection allows extensions no parser supports: "
            f"{', '.join(unsupported)}"
        )


class ConnectorPool:
    """Per-run connectors for one worker, bounded and closed on eviction.

    Entries are keyed by ``(tenant_id, fingerprint, task_id)``: every activity of
    one run shares a connector, while a later run, or the same run after an
    edit, builds its own from the snapshot it started with. A build's lock lives only
    while a caller holds or awaits it, so a refused run leaves nothing behind.

    Args:
        revisions: Stored snapshots the run connectors are built from.
        secrets: Resolves the credential references of a snapshot.
        destination_policy: Hosts connectors may reach beyond public addresses; every
            connector the pool builds receives it.
        parser: Attachment parser for connectors that accept one.
        rate_limiter: Limiter shared by the connectors that use one.
        capacity: Connectors kept before the least recently used is closed.
    """

    def __init__(  # noqa: PLR0913 - the stores and settings the pool composes
        self,
        *,
        revisions: ConnectionRevisionRepositoryPort,
        secrets: SecretResolver,
        destination_policy: DestinationPolicy,
        parser: HarborParserRegistry | None = None,
        rate_limiter: ConnectorRateLimiter | None = None,
        capacity: int = DEFAULT_POOL_CAPACITY,
    ) -> None:
        """Start with an empty cache and the worker's connector dependencies."""
        self._revisions = revisions
        self._secrets = secrets
        self._parser = parser
        self._rate_limiter = rate_limiter
        self._destination_policy = destination_policy
        self._capacity = capacity
        self._entries: OrderedDict[tuple[str, str, str], HarborConnector] = OrderedDict()
        self._locks: WeakValueDictionary[tuple[str, str, str], asyncio.Lock] = WeakValueDictionary()

    async def connector(
        self,
        *,
        tenant_id: str,
        task_id: str,
        configuration_fingerprint: str,
        run_settings: RunSettings | None = None,
    ) -> HarborConnector:
        """Return the run's connector, building it from its snapshot on first use.

        Every activity of one run shares the connector, so the first call's
        ``run_settings`` stay in force for the whole run.

        Args:
            tenant_id: Tenant of the run.
            task_id: The run the connector belongs to.
            configuration_fingerprint: Fingerprint of the run's connection snapshot.
            run_settings: The run's pinned settings; its ``capture.*`` overrides
                narrow the connection's own size and extension limits.

        Returns:
            The run's connector facade.

        Raises:
            ConnectorConfigurationError: The snapshot is unknown or its values are rejected.
            SecretUnavailableError: A referenced secret cannot be read on this worker.
        """
        key = (tenant_id, configuration_fingerprint, task_id)
        if key in self._entries:
            self._entries.move_to_end(key)
            return self._entries[key]
        async with self._locks.setdefault(key, asyncio.Lock()):
            connector = self._entries.get(key)
            if connector is None:
                connector = await self._build(tenant_id, configuration_fingerprint, run_settings)
                self._entries[key] = connector
                await self._evict()
        return connector

    async def snapshot(
        self, *, tenant_id: str, configuration_fingerprint: str
    ) -> ConnectionSnapshot:
        """Return the stored snapshot behind a fingerprint.

        Args:
            tenant_id: Tenant that owns the connection.
            configuration_fingerprint: Fingerprint of the connection revision.

        Returns:
            The connection snapshot.

        Raises:
            ConnectorConfigurationError: No snapshot has this fingerprint. Deleting a
                connection deletes its snapshots, so a later retry of an old run ends here.
        """
        snapshot = await self._revisions.get(
            tenant_id=tenant_id, fingerprint=configuration_fingerprint
        )
        if snapshot is None:
            raise ConnectorConfigurationError(
                f"connection revision {configuration_fingerprint!r} is unknown; if the "
                "connection was deleted since, start a new ingestion instead of a retry"
            )
        return snapshot

    async def aclose(self) -> None:
        """Close every pooled connector."""
        entries = list(self._entries.values())
        self._entries.clear()
        await asyncio.gather(*(asyncio.to_thread(c.close) for c in entries), return_exceptions=True)

    async def _build(
        self, tenant_id: str, fingerprint: str, run_settings: RunSettings | None = None
    ) -> HarborConnector:
        """Load the snapshot, resolve its secrets and construct the connector."""
        snapshot = await self.snapshot(tenant_id=tenant_id, configuration_fingerprint=fingerprint)
        try:
            secret_values = await self._secrets.resolve_credentials(
                snapshot.credentials, tenant_id=tenant_id
            )
        except EnvSecretUnavailableError as error:
            # The API can legitimately lack a variable that the worker has.
            log_event(
                logger,
                "connections.env_secret_unavailable",
                level=logging.WARNING,
                hint="Check the env reference, set the variable and recreate the worker",
                env_var=error.safe_name,
                reason=error.reason,
            )
            raise
        connector = await asyncio.to_thread(
            build_connector,
            snapshot,
            secret_values,
            parser=self._parser,
            rate_limiter=self._rate_limiter,
            destination_policy=self._destination_policy,
            run_settings=run_settings,
        )
        log_event(
            logger,
            "ingestion.connector_built",
            connector_type=snapshot.source_type,
            fingerprint_id=fingerprint,
        )
        return connector

    async def _evict(self) -> None:
        """Close the least recently used connectors beyond capacity."""
        while len(self._entries) > self._capacity:
            _, evicted = self._entries.popitem(last=False)
            try:
                await asyncio.to_thread(evicted.close)
            except Exception as error:  # noqa: BLE001 - a connector that fails to close must not stop eviction
                log_failure(
                    logger,
                    "ingestion.connector_close_failed",
                    error,
                    FailureKind.EXPECTED,
                    reason="evicted",
                )


def require_fingerprint(fingerprint: str | None) -> str:
    """Return a run's connection fingerprint.

    Args:
        fingerprint: The fingerprint the run recorded, if any.

    Returns:
        The fingerprint.

    Raises:
        ConnectorConfigurationError: The run predates connection revisions.
    """
    if not fingerprint:
        raise ConnectorConfigurationError("the run has no connection revision; start a new sync")
    return fingerprint


class ConnectionHealth:
    """Keep a connection's status in step with what its runs see.

    Recording a status is best effort: a failure is logged and never fails the run.

    Args:
        connections: Stored connections whose status changes; ``None`` records nothing.
    """

    def __init__(self, connections: ConnectionRepositoryPort | None) -> None:
        """Disable health updates when the worker has no connection repository."""
        self._connections = connections

    async def record_failure(
        self, *, tenant_id: str, source_key: str, error: BaseException
    ) -> None:
        """Mark the connection ``needs_reauth`` when ``error`` rejects its credentials."""
        if self._connections is None or not isinstance(
            error, (SourceAuthenticationError, SourceAuthorizationError)
        ):
            return
        try:
            await self._connections.set_status(
                tenant_id=tenant_id,
                source_key=source_key,
                status="needs_reauth",
                detail={"error_category": "auth_invalid"},
                only_from=frozenset({"active", "needs_reauth"}),
            )
        except Exception as record_error:  # noqa: BLE001 - recording a status never fails the run
            log_failure(
                logger,
                "ingestion.connection_status_record_failed",
                record_error,
                FailureKind.EXPECTED,
                status="needs_reauth",
            )

    async def record_success(self, *, tenant_id: str, source_key: str) -> None:
        """Mark a ``needs_reauth`` connection ``active`` once a run authenticates again."""
        if self._connections is None:
            return
        try:
            await self._connections.set_status(
                tenant_id=tenant_id,
                source_key=source_key,
                status="active",
                only_from=frozenset({"needs_reauth"}),
            )
        except Exception as record_error:  # noqa: BLE001 - recording a status never fails the run
            log_failure(
                logger,
                "ingestion.connection_status_record_failed",
                record_error,
                FailureKind.EXPECTED,
                status="active",
            )
