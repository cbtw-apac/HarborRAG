"""The deterministic embedder answers requests as the embedding client port does."""

from __future__ import annotations

import pytest

from harborrag_core.models.embed import HarborEmbedRequest
from harborrag_runtime.testing.deterministic_embedder import (
    EMBEDDING_DIMENSIONS,
    DeterministicEmbedClient,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_deterministic_embedder_answers_a_request_and_refuses_raw_inputs() -> None:
    """Each input gets a vector from its length alone, and raw inputs are refused.

    Mutant killed: vectors taken from anything but the input's length, which makes the
    same text embed differently across a reset.
    """
    client = DeterministicEmbedClient()

    response = await client.aembed(request=HarborEmbedRequest(inputs=("abc", "abcdef")))

    assert [embedding.value for embedding in response.embeddings] == [
        (3.0, 1.0, 0.5),
        (6.0, 1.0, 0.5),
    ]
    assert {len(embedding.value) for embedding in response.embeddings} == {EMBEDDING_DIMENSIONS}
    assert client.inputs == ["abc", "abcdef"]
    with pytest.raises(ValueError, match="needs a request"):
        await client.aembed("abc")
