"""Model calls that carry a caller's question or passages are sensitive and never cached.

A cached query embedding, rerank or chat answer could be served to another caller, so
each request a search or a chat turn sends to a model is marked sensitive and uncacheable.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from harborrag_core.domain.identity import MemoryIdentity
from harborrag_core.models.embed import EmbeddingPurpose, HarborEmbedRequest
from harborrag_core.models.rerank import HarborRerankRequest
from harborrag_engine.retrieval.service.contracts import RetrievalOptions
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import FakeEmbedClient, reader_access
from harborrag_engine.testing.retrieval_fakes import policy as _policy
from harborrag_engine.testing.retrieval_fakes import resources as _resources
from harborrag_runtime.application.chat.prompting import build_chat_request

pytestmark = [pytest.mark.unit, pytest.mark.acl]

QUESTION = "What is the activity timeout?"


class _RecordingRerankClient:
    """A rerank client that keeps the lane order and records each request.

    Attributes:
        requests: Every request passed to ``arerank``, in order.
    """

    requests: list[HarborRerankRequest]

    def __init__(self) -> None:
        self.requests = []

    async def arerank(self, *, request: HarborRerankRequest) -> SimpleNamespace:
        """Record ``request`` and rank its documents in the order given."""
        self.requests.append(request)
        return SimpleNamespace(
            results=tuple(
                SimpleNamespace(index=index, relevance_score=1.0 - index / 10)
                for index in range(len(request.documents))
            )
        )


@pytest.mark.asyncio
async def test_query_embedding_rerank_and_chat_calls_are_sensitive_and_uncacheable() -> None:
    """A reranked search and the chat answer request send only sensitive, uncacheable calls.

    One search with reranking makes the query embedding and the rerank call, and the chat
    answer request is built from the same question.

    Mutant killed: ``cacheable=True`` on query embeddings, which lets a model client cache
    one caller's question and serve its vector to another.
    """
    embed = FakeEmbedClient()
    rerank = _RecordingRerankClient()
    service = RuntimeRetrievalService(
        resources=replace(_resources(embed=embed), rerank_client=rerank), policy=_policy()
    )

    report = await service.retrieve(
        QUESTION,
        tenant_id="tenant-1",
        top_k=2,
        options=RetrievalOptions(rerank=True),
        access=reader_access(),
    )
    chat = build_chat_request(
        QUESTION,
        identity=MemoryIdentity(
            tenant_id="tenant-1",
            principal_id="user:usr_reader",
            user_id="usr_reader",
            session_id=None,
        ),
    )

    assert report.results
    (query,) = embed.requests
    assert isinstance(query, HarborEmbedRequest)
    assert query.purpose is EmbeddingPurpose.QUERY
    assert query.cacheable is False
    assert query.sensitive is True
    (ranked,) = rerank.requests
    assert ranked.query == QUESTION
    assert ranked.cacheable is False
    assert ranked.sensitive is True
    assert chat.cacheable is False
    assert chat.sensitive is True
