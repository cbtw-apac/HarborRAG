"""Port through which the canary reset writes projects, sources and documents.

The reset decides what to write and a sink only writes it to one place, such as the release
path in tests or a running stack. Every method is idempotent, and every method refuses a
tenant that is not one of the corpus's test tenants before it reads or writes anything.
Project and source IDs come from the sink, never from the corpus's ID helpers.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.canary_corpus import CanaryDocument, CanaryProject, CanarySource


@dataclass(frozen=True)
class SinkSource:
    """A source a sink holds, by its key and the IDs access grants name.

    Attributes:
        source_key: The source's key; for a corpus source, its corpus key.
        project_id: ID of the project that holds the source.
        source_id: ID that access grants name.
        project_key: Corpus project key when the sink uses a different project ID.
            Leave unset only when the project ID itself identifies the project key.
    """

    source_key: str
    project_id: ProjectId
    source_id: SourceId
    project_key: str | None = None


@runtime_checkable
class CanarySourceSink(Protocol):
    """Creates, lists, removes and fills the sources of a canary test tenant.

    Each method raises ``CanaryResetRefusedError`` (``NOT_A_TEST_TENANT``) for a tenant
    that is not a test tenant of the sink's corpus, and then has read or written nothing.
    """

    async def sources(self, tenant_id: TenantId) -> tuple[SinkSource, ...]:
        """List every source the tenant holds, whether the corpus names it or not.

        Args:
            tenant_id: Tenant whose sources to list.

        Returns:
            Each source with its key and IDs.
        """
        ...

    async def ensure_project(self, project: CanaryProject) -> ProjectId:
        """Create the project in its tenant if it is missing.

        Args:
            project: Corpus project to create.

        Returns:
            The project's ID, whether it was created now or before.
        """
        ...

    async def ensure_source(self, source: CanarySource, *, tenant_id: TenantId) -> SinkSource:
        """Create the source in its project if it is missing; the project must exist.

        Args:
            source: Corpus source, or extra source, to create.
            tenant_id: Tenant that holds the source's project.

        Returns:
            The source with its IDs, whether it was created now or before.
        """
        ...

    async def remove_source(self, source: SinkSource, *, tenant_id: TenantId) -> None:
        """Remove a source together with its documents.

        Args:
            source: Source to remove, as ``sources`` or ``ensure_source`` returned it.
            tenant_id: Tenant that holds the source.

        Raises:
            HarborInUseError: An access grant still names the source; revoke it first.
        """
        ...

    async def ingest(
        self, source: SinkSource, documents: Sequence[CanaryDocument], *, tenant_id: TenantId
    ) -> None:
        """Ingest each document into the source, so the source holds exactly these ones.

        Returns only when ingestion has ended. Any other document of the source is removed.
        A sink may first release a new document's superseded versions, oldest first, so the
        stores hold its retired versions too. Ingesting unchanged documents again creates
        no new version.

        Args:
            source: Source to ingest into.
            documents: Every document the source should hold.
            tenant_id: Tenant that holds the source.

        Raises:
            HarborError: Ingestion failed; the message names the source key, never
                document text.
        """
        ...
