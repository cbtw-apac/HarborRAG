"""Query embedding and projection payload materialization for retrieval."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_core.indexing import VectorSearchResult
from harborrag_core.models.embed import EmbeddingPurpose, HarborEmbedRequest
from harborrag_core.ports.model_clients import AsyncHarborEmbedClientProtocol
from harborrag_core.security.citation_links import safe_citation_locator

from .contracts import RetrievalPolicy
from .errors import model_outage_as_unavailable
from .payload import optional_text, section_path
from .validation import required_text, required_text_values

_LOAD_CONCURRENCY = 8

logger = logging.getLogger("harborrag.engine.retrieval.service.result_loader")


class EvidenceResultLoader:
    """Materialize bounded evidence results without adding repository authority.

    Args:
        embed_client: Client that embeds the query text.
        policy: Retrieval policy naming the embedding model and its dimensions.
    """

    def __init__(
        self,
        embed_client: AsyncHarborEmbedClientProtocol,
        policy: RetrievalPolicy,
    ) -> None:
        """Bind query embeddings to the index dimensions in the retrieval policy."""
        self._embed = embed_client
        self._policy = policy

    async def dense_vector(self, query: str) -> tuple[float, ...]:
        """Embed ``query`` as a non-cacheable query vector.

        Args:
            query: The question to search for.

        Returns:
            The vector, with the policy's number of dimensions.

        Raises:
            HarborUnavailableError: The embedding model is down, slow or rate limited, so a
                later try may succeed.
        """
        request = HarborEmbedRequest(
            inputs=(query,),
            logical_model=self._policy.embedding_model,
            dimensions=self._policy.embedding_dimensions,
            purpose=EmbeddingPurpose.QUERY,
            normalize=self._policy.normalize_embeddings,
            cacheable=False,
            sensitive=True,
        )
        with model_outage_as_unavailable("embedding"):
            response = await self._embed.aembed(request=request)
        value = response.embeddings[0].value
        if not isinstance(value, tuple):
            raise ValueError("retrieval requires a float query embedding")
        if len(value) != self._policy.embedding_dimensions:
            raise ValueError("retrieval embedding has an unexpected dimension")
        return value

    async def load_candidates(
        self,
        candidates: Sequence[VectorSearchResult],
        *,
        request_id: str,
    ) -> tuple[list[tuple[VectorSearchResult, RetrievalResult]], int]:
        """Materialize candidates concurrently, skipping malformed payloads."""
        load_limit = asyncio.Semaphore(_LOAD_CONCURRENCY)

        async def load(candidate: VectorSearchResult) -> RetrievalResult:
            async with load_limit:
                return self.result(candidate, storage_hosts=self._policy.object_store_hosts)

        loaded = await asyncio.gather(
            *(load(candidate) for candidate in candidates),
            return_exceptions=True,
        )
        results: list[tuple[VectorSearchResult, RetrievalResult]] = []
        failures = 0
        for candidate, result in zip(candidates, loaded, strict=True):
            if isinstance(result, Exception):
                failures += 1
                logger.warning(
                    "Skipping malformed or unreadable retrieval candidate",
                    extra={
                        "request_id": request_id,
                        "candidate_id": str(candidate.id),
                        "error_code": type(result).__name__,
                    },
                )
                continue
            if isinstance(result, BaseException):
                raise result
            results.append((candidate, result))
        return results, failures

    @staticmethod
    def result(
        candidate: VectorSearchResult, *, storage_hosts: frozenset[str] = frozenset()
    ) -> RetrievalResult:
        """Build a retrieval result from a candidate's payload.

        Older evidence payloads predate the provenance fields, so those keys are
        always present, empty when absent, to keep the public metadata shape stable.
        The citation locator keeps only what ``safe_citation_locator`` lets through, so no
        signature, credential or object-store link reaches a caller.

        Args:
            candidate: Vector search hit whose payload holds the evidence.
            storage_hosts: Hosts whose links no citation may show.

        Returns:
            The evidence text, scores and public metadata.

        Raises:
            ValueError: The payload lacks a required identity or content field.
        """
        payload = candidate.payload
        metadata: dict[str, object] = {
            "document_id": required_text(payload, "document_id"),
            "document_version_id": required_text(payload, "document_version_id"),
            "document_kind": optional_text(payload, "document_kind"),
            "record_kind": required_text(payload, "record_kind"),
            "chunk_kind": required_text_values(payload, "chunk_kind"),
            "connector_type": required_text(payload, "connector_type"),
            "citation_locator": safe_citation_locator(
                payload.get("citation_locator"), storage_hosts=storage_hosts
            ),
            "quality_score": payload.get("quality_score"),
            "raw_score": candidate.raw_score,
            "retrieval_source": "qdrant-authoritative",
            "document_title": optional_text(payload, "document_title"),
            "section_path": section_path(payload),
        }
        for key in (
            "source_scope_id",
            "source_item_id",
            "parent_source_item_id",
            "issue_key",
            "content_hash",
        ):
            value = payload.get(key)
            if value is not None:
                metadata[key] = value
        return RetrievalResult(
            id=required_text(payload, "chunk_id"),
            text=required_text(payload, "content"),
            score=candidate.score,
            relevance=candidate.relevance,
            metadata=metadata,
        )
