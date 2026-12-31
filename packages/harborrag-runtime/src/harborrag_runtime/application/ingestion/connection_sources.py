"""Ingestion inputs prepared from stored connections."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.run_contracts import (
    PreparedSourceSubmission,
    RunSettings,
    SourceSubmission,
)
from harborrag_core.ingestion.source_query import ProcessingProfileInput
from harborrag_core.observability.log_events import FailureKind, log_failure
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.config.connectors.importing import import_connectors_once
from harborrag_runtime.config.connectors.models import source_types
from harborrag_runtime.config.errors import ConnectorConfigurationError
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config_store.run_settings import RunSettingsResolver
from harborrag_runtime.ingestion.connections import (
    ConnectionResolver,
    ResolvedConnection,
    SourceLabelResolver,
)

type SourcePreparation = Callable[..., PreparedSourceSubmission]

logger = logging.getLogger("harborrag.runtime.application.ingestion.connection_sources")


class ConnectionSourceInputBuilder:
    """Resolve the submission's connection, then prepare its provider-neutral input.

    Args:
        control_plane: Returns the control-plane repositories that hold the connections.
        prepare: Builds the prepared submission from settings, submission and connection.
    """

    def __init__(
        self,
        control_plane: Callable[[], ControlPlaneRepositories],
        prepare: SourcePreparation,
    ) -> None:
        self._control_plane = control_plane
        self._prepare = prepare
        self._import_checked = False
        self._import_lock = asyncio.Lock()

    async def __call__(
        self, settings: RuntimeSettings, submission: SourceSubmission
    ) -> PreparedSourceSubmission:
        """Prepare ``submission`` against the connection it names.

        Args:
            settings: Runtime settings; name the ``connectors.yaml`` file imported once.
            submission: The run's source submission, naming its connection.

        Returns:
            The provider-neutral input of the run.

        Raises:
            ConnectionNotFoundError: The connection does not exist in the tenant.
            ConnectionUnavailableError: The connection is being deleted.
            SourceMappingError: The connection maps to no project of its tenant.
            ConnectionValidationError: Its stored values fail its schema.
        """
        await self._import_once(settings)
        connection = await self.resolve(submission)
        return self._prepare(settings, submission, connection=connection)

    async def expected_processing(
        self,
        settings: RuntimeSettings,
        submission: SourceSubmission,
        *,
        configuration_fingerprint: str,
        run_settings: RunSettings | None,
    ) -> ProcessingProfileInput:
        """Build the processing profile this deployment would give a stored run now.

        The run's own connection revision and pinned settings are used, as a worker uses them.
        An edited, invalid or deleted connection therefore does not change the answer. No
        profile depends on access labels, so the prepared submission gets stand-in ones and
        only its profile is returned.

        Args:
            settings: Runtime settings of this deployment.
            submission: Names the run, its tenant and its connection.
            configuration_fingerprint: Fingerprint of the connection revision the run stored.
            run_settings: The settings the run pinned when it started, or ``None`` for none.

        Returns:
            The profile the deployment's own source preparation builds now.

        Raises:
            ConnectorConfigurationError: The connection revision is not stored.
        """
        revisions = self._control_plane().connection_revisions
        snapshot = (
            await revisions.get(
                tenant_id=submission.tenant_id, fingerprint=configuration_fingerprint
            )
            if revisions is not None
            else None
        )
        if snapshot is None:
            raise ConnectorConfigurationError(
                f"connection revision {configuration_fingerprint!r} is unknown"
            )
        connection = ResolvedConnection(
            snapshot,
            source_types.get(snapshot.source_type),
            labels=SourceLabels(submission.tenant_id, snapshot.source_key, snapshot.source_key),
            run_settings=run_settings,
        )
        return self._prepare(settings, submission, connection=connection).processing

    async def _import_once(self, settings: RuntimeSettings) -> None:
        """Run the one-time ``connectors.yaml`` import before this process's first submit.

        A failed import is recorded and logged, never retried, so submits of
        stored connections keep working.
        """
        async with self._import_lock:
            if self._import_checked:
                return
            control_plane = self._control_plane()
            try:
                await import_connectors_once(
                    settings.connector_config_path,
                    tenant_id=settings.tenant_id,
                    projects=control_plane.projects,
                    connections=control_plane.connections,
                    settings=control_plane.settings,
                )
            except Exception as error:  # noqa: BLE001 - a broken file must not block stored connections
                log_failure(
                    logger,
                    "ingestion.connector_catalog_import_failed",
                    error,
                    FailureKind.EXPECTED,
                    config_path=str(settings.connector_config_path),
                    tenant_id=settings.tenant_id,
                )
            self._import_checked = True

    async def resolve(self, submission: SourceSubmission) -> ResolvedConnection:
        """Load, label and snapshot the connection a submission names."""
        control_plane = self._control_plane()
        if control_plane.connection_revisions is None:
            raise HarborUnavailableError("connection revisions are not configured")
        resolver = ConnectionResolver(
            control_plane.connections,
            control_plane.connection_revisions,
            labels=SourceLabelResolver(control_plane.connections, control_plane.projects),
            run_settings=(
                RunSettingsResolver(control_plane.config)
                if control_plane.config is not None
                else None
            ),
        )
        return await resolver.resolve(
            tenant_id=submission.tenant_id,
            source_key=submission.connection_id or submission.connector_name,
        )
