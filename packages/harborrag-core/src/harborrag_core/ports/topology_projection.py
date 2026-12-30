"""Rebuildable, isolated semantic topology projection boundary.

Every record a build writes carries the labels of the build's document, and
verification compares them too.
"""

from typing import Protocol

from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.storage import StorageOperationContext
from harborrag_core.topology.records import DocumentTopologyBuild


class TopologyProjectionPort(Protocol):
    """Write, verify and delete one topology build in the graph store."""

    async def write(
        self,
        build: DocumentTopologyBuild,
        *,
        labels: SourceLabels,
        context: StorageOperationContext,
    ) -> None:
        """Write the build's records, each stamped with ``labels``; safe to repeat.

        Args:
            build: The accepted build to project.
            labels: Labels of the build's document.
            context: Storage context of the tenant that owns the build.

        Raises:
            SourceLabelsInvalidError: ``labels`` belong to another tenant than ``context``.
        """
        ...

    async def verify(
        self,
        build: DocumentTopologyBuild,
        *,
        labels: SourceLabels,
        context: StorageOperationContext,
    ) -> bool:
        """Report whether the stored records match the build and carry ``labels``.

        Args:
            build: The build that was written.
            labels: Labels of the build's document.
            context: Storage context of the tenant that owns the build.

        Returns:
            ``True`` when the store holds exactly the build's records.

        Raises:
            SourceLabelsInvalidError: ``labels`` belong to another tenant than ``context``.
        """
        ...

    async def delete_build(self, build_id: str, *, context: StorageOperationContext) -> None:
        """Delete the build's records and the descriptions it wrote on other nodes."""
        ...
