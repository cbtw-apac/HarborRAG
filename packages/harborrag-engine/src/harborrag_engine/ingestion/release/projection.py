"""Build, write, verify, and publish document projections."""

from __future__ import annotations

import asyncio

from harborrag_core.contracts.errors import LabelGap, SourceLabelsInvalidError
from harborrag_core.ingestion import (
    DocumentVersionState,
    ProjectionVerificationError,
    PublicationPolicy,
)
from harborrag_core.ingestion.label_rules import GraphWriteLabels
from harborrag_engine.ingestion import (
    ProjectionManifestInput,
    VectorProjectionBuilder,
    VectorProjectionInput,
)
from harborrag_engine.ingestion.release.dependencies import DocumentReleaseDependencies
from harborrag_engine.ingestion.release.lifecycle import DocumentVersionLifecycle
from harborrag_engine.ingestion.release.models import (
    DocumentReleaseOutcome,
    DocumentReleaseRequest,
    require_labels,
    stored_document_labels,
)
from harborrag_engine.ingestion.release.projection_coordinator import (
    DocumentProjectionCoordinator,
    ProjectionVerificationRequest,
)
from harborrag_engine.ingestion.release.projection_material import (
    ProjectionMaterialLoader,
    vector_batch,
)
from harborrag_engine.ingestion.release.stage_models import PreparedDocumentStage


def graph_write_labels(request: DocumentReleaseRequest) -> GraphWriteLabels:
    """Return the labels the release's graph write stamps, by rule GL.

    The writer's scope is the source scope without surrounding spaces, the form the
    chunker stamps on every chunk and so the scope the graph builder keys records with.

    Args:
        request: The document's release request.

    Returns:
        The run's labels with the document's own source scope.

    Raises:
        SourceLabelsInvalidError: The request was planned without labels.
    """
    return GraphWriteLabels(
        require_labels(request), request.source_identity.source_scope_id.strip()
    )


class DocumentProjectionStages:
    """Build, stage, verify, and publish rebuildable retrieval projections.

    Args:
        dependencies: Ports and stores the stages read and write.
    """

    def __init__(self, dependencies: DocumentReleaseDependencies) -> None:
        self._dependencies = dependencies
        self._vectors = VectorProjectionBuilder()
        self._publication = PublicationPolicy()
        self._coordinator = DocumentProjectionCoordinator(
            projection_artifacts=dependencies.projection_artifacts,
            vector_store=dependencies.vector_store,
            graph_store=dependencies.graph_store,
        )
        self._lifecycle = DocumentVersionLifecycle(
            control=dependencies.control,
            canonical_artifacts=dependencies.canonical_artifacts,
            chunk_reader=dependencies.chunk_reader,
            projection_artifacts=dependencies.projection_artifacts,
            failures=dependencies.failures,
        )
        self._material = ProjectionMaterialLoader(
            dependencies,
            self._coordinator,
        )

    async def build_relations(
        self,
        request: DocumentReleaseRequest,
        prepared: PreparedDocumentStage,
    ) -> None:
        """Move the version to ``REPRESENTATIONS_READY`` so a failed version re-enters replay.

        Only the state step remains. The relations it used to build and store were
        write-only: nothing reads the relation artifact, ``build_projections`` rebuilds the
        same graph, and ``graph.jsonl`` carries the edges. Skipping it saves a full reload of
        canonical, chunks and representations per document.
        """
        if not prepared.requires_processing:
            return
        del request
        await self._lifecycle.advance(
            prepared.document_version_id,
            DocumentVersionState.REPRESENTATIONS_READY,
        )

    async def build_projections(
        self,
        request: DocumentReleaseRequest,
        prepared: PreparedDocumentStage,
    ) -> None:
        """Build the vector and graph projections and save the projection manifest."""
        if not prepared.requires_processing:
            return
        material = await self._material.load(request, prepared)
        graph = self._material.graph(request, material)
        vectors = self._vectors.build(
            VectorProjectionInput(
                chunks=material.chunks,
                representations=material.representations,
                chunk_artifacts=material.chunk_artifacts,
                graph=graph,
            )
        )
        context = self._material.context(request)
        (
            projection_references,
            comment_result,
            table_references,
        ) = await asyncio.gather(
            self._coordinator.persist(
                document_id=prepared.document_id,
                document_version_id=prepared.document_version_id,
                vectors=vectors,
                graph=graph,
                context=context,
            ),
            self._dependencies.comment_artifacts.put(
                material.document,
                document_version_id=prepared.document_version_id,
                context=context,
            ),
            self._dependencies.table_artifacts.put_all(
                material.document.table_artifacts,
                document_id=prepared.document_id,
                document_version_id=prepared.document_version_id,
                context=context,
            ),
        )
        vector_reference, graph_reference = projection_references
        comments, comment_reference = comment_result
        manifest = self._coordinator.manifest(
            ProjectionManifestInput(
                document_id=prepared.document_id,
                document_version_id=prepared.document_version_id,
                chunks=material.chunks,
                vectors=vectors,
                graph=graph,
                canonical_table_ids=tuple(
                    sorted(table.table_id for table in material.document.table_artifacts)
                ),
                table_artifacts=table_references,
                canonical_comment_ids=tuple(comment.comment_id for comment in comments.comments),
                comment_artifact=comment_reference,
                vector_artifact=vector_reference,
                graph_artifact=graph_reference,
            )
        )
        await self._dependencies.control.document_versions.save_projection_manifest(manifest)

    async def write_vector_projection(
        self,
        request: DocumentReleaseRequest,
        prepared: PreparedDocumentStage,
    ) -> None:
        """Stage the manifest's vector projection in the vector store."""
        if not prepared.requires_processing:
            return
        manifest = await self._material.manifest(prepared.document_version_id)
        if manifest.vector_artifact is None:
            raise ValueError("vector projection artifact is unavailable")
        points = await self._dependencies.projection_artifacts.get_vector_projection(
            manifest.vector_artifact,
            context=self._material.context(request),
        )
        await self._dependencies.vector_store.stage(
            vector_batch(points),
            labels=require_labels(request),
            context=self._material.context(request),
        )

    async def write_graph_projection(
        self,
        request: DocumentReleaseRequest,
        prepared: PreparedDocumentStage,
    ) -> None:
        """Write the manifest's graph projection with the run's labels and mark it staged."""
        if not prepared.requires_processing:
            return
        manifest = await self._material.manifest(prepared.document_version_id)
        if manifest.graph_artifact is None:
            raise ValueError("graph projection artifact is unavailable")
        nodes, relations = await self._dependencies.projection_artifacts.get_graph_projection(
            manifest.graph_artifact,
            context=self._material.context(request),
        )
        await self._dependencies.graph_store.write_projection(
            nodes,
            relations,
            labels=graph_write_labels(request),
            context=self._material.context(request),
        )
        await self._lifecycle.advance(
            prepared.document_version_id,
            DocumentVersionState.PROJECTIONS_STAGED,
        )

    async def verify_projections(
        self,
        request: DocumentReleaseRequest,
        prepared: PreparedDocumentStage,
    ) -> None:
        """Verify both projections against their stores and mark the version verified.

        Args:
            request: The document's release request.
            prepared: The staged candidate version.

        Raises:
            ProjectionVerificationError: The projections do not match the manifest.
        """
        if not prepared.requires_processing:
            return
        material = await self._material.load(request, prepared)
        manifest = await self._material.manifest(prepared.document_version_id)
        vectors, graph = await self._material.projection_batches(
            manifest,
            request=request,
        )
        comment_ids: tuple[str, ...] = ()
        if manifest.comment_artifact is not None:
            comments = await self._dependencies.comment_artifacts.get(
                manifest.comment_artifact,
                context=self._material.context(request),
            )
            comment_ids = tuple(comment.comment_id for comment in comments.comments)
        verification = await self._coordinator.verify(
            ProjectionVerificationRequest(
                manifest=manifest,
                document=material.document,
                chunks=material.chunks,
                vectors=vectors,
                graph=graph,
                canonical_comment_ids=comment_ids,
            ),
            context=self._material.context(request),
        )
        if not verification.valid:
            raise ProjectionVerificationError(
                "projection verification failed: " + "; ".join(verification.cross_projection_errors)
            )
        await self._dependencies.control.document_versions.mark_verified(
            prepared.document_version_id
        )

    async def publish_version(
        self,
        request: DocumentReleaseRequest,
        prepared: PreparedDocumentStage,
    ) -> DocumentReleaseOutcome:
        """Publish the candidate version when its decision requires publication.

        The version goes ACTIVE only when the run, the document's row and every stored
        point of the version carry the run's labels. A retried publish, or a force repair
        of the version that is already active, skips that check.

        Args:
            request: The document's release request, whose labels the version must carry.
            prepared: The staged candidate version.

        Returns:
            The release outcome with projection counts when the version was processed.

        Raises:
            RuntimeError: The candidate version no longer exists.
            SourceLabelsInvalidError: The run, the document's row or a point of the
                version lacks the run's labels. Nothing is published.
        """
        if not self._publication.requires_publication(prepared.decision):
            return DocumentReleaseOutcome(
                document_id=prepared.document_id,
                document_version_id=prepared.document_version_id,
                decision=prepared.decision,
            )
        snapshot = await self._dependencies.control.document_versions.get_version(
            prepared.document_version_id
        )
        if snapshot is None:
            raise RuntimeError("publication candidate disappeared")
        is_current_active = False
        if snapshot.state == DocumentVersionState.ACTIVE:
            active = await self._dependencies.control.document_versions.active_snapshot(
                prepared.document_id
            )
            is_current_active = active is not None and str(active.document_version_id) == str(
                prepared.document_version_id
            )
        self._publication.require_publishable(
            decision=prepared.decision,
            state=snapshot.state,
            requires_processing=prepared.requires_processing,
            is_current_active=is_current_active,
        )
        if not (snapshot.state == DocumentVersionState.ACTIVE and is_current_active):
            await self._check_labels(request, prepared)
        publication = await self._dependencies.control.publisher.publish(
            document_id=prepared.document_id,
            candidate_document_version_id=prepared.document_version_id,
        )
        if not prepared.requires_processing:
            return DocumentReleaseOutcome(
                document_id=prepared.document_id,
                document_version_id=prepared.document_version_id,
                decision=prepared.decision,
                publication=publication,
            )
        manifest = await self._material.manifest(prepared.document_version_id)
        return DocumentReleaseOutcome(
            document_id=prepared.document_id,
            document_version_id=prepared.document_version_id,
            decision=prepared.decision,
            evidence_chunks=len(manifest.evidence_point_ids),
            graph_nodes=len(manifest.graph_node_keys),
            graph_relations=len(manifest.graph_relation_ids),
            publication=publication,
        )

    async def _check_labels(
        self,
        request: DocumentReleaseRequest,
        prepared: PreparedDocumentStage,
    ) -> None:
        """Refuse publication unless the run, the document row and every point are labelled.

        Args:
            request: The document's release request, whose labels are the expected ones.
            prepared: The candidate version about to be published.

        Raises:
            SourceLabelsInvalidError: The run has no labels, the document's row has none
                or other ones, or a stored point of the version lacks the run's labels.
        """
        labels = require_labels(request)
        stored = await stored_document_labels(
            self._dependencies.control.document_versions, prepared.document_id
        )
        if stored != labels:
            raise SourceLabelsInvalidError(LabelGap.DOCUMENT_MISMATCH)
        unlabelled = await self._dependencies.vector_store.unlabelled_point_count(
            prepared.document_version_id,
            labels,
            context=self._material.context(request),
        )
        if unlabelled > 0:
            raise SourceLabelsInvalidError(LabelGap.CHUNK_UNLABELLED)
