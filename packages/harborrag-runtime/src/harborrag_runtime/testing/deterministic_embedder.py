"""An embedding client double whose vectors depend only on the input text.

Test support only: nothing in production imports this module. A vector depends on the
length of its input alone, so the same text always gets the same vector and no model or
network is involved.
"""

from __future__ import annotations

from harborrag_core.models.embed import (
    EmbeddingInput,
    HarborEmbedding,
    HarborEmbedRequest,
    HarborEmbedResponse,
    RawEmbeddingInput,
)

EMBEDDING_DIMENSIONS = 3
"""Width of every vector the deterministic embedder returns."""
_NAME = "deterministic"


class DeterministicEmbedClient:
    """Embedding client that maps each input to ``(len(input), 1.0, 0.5)``.

    Under cosine similarity, texts longer than a query rank lower the longer they are, and
    texts of equal length tie. It records every input and takes requests only, not raw
    inputs.

    Attributes:
        inputs: Every input embedded, in call order.
        requests: Every request passed to ``aembed``, in call order.
    """

    inputs: list[EmbeddingInput]
    requests: list[HarborEmbedRequest]

    def __init__(self) -> None:
        self.inputs = []
        self.requests = []

    async def aembed(
        self,
        inputs: RawEmbeddingInput | None = None,
        *,
        request: HarborEmbedRequest | None = None,
        model: str | None = None,
        **kwargs: object,
    ) -> HarborEmbedResponse:
        """Record ``request`` and return one three-dimension vector per input.

        Args:
            inputs: Ignored; pass ``request`` instead.
            request: Inputs to embed; only their lengths are read.
            model: Ignored.
            **kwargs: Ignored.

        Returns:
            Each input's ``index`` and ``value``, in input order.
        """
        del inputs, model, kwargs
        if request is None:
            raise ValueError("the deterministic embedder needs a request")
        self.requests.append(request)
        self.inputs.extend(request.inputs)
        return HarborEmbedResponse(
            embeddings=tuple(
                HarborEmbedding(index=index, value=(float(len(text)), 1.0, 0.5))
                for index, text in enumerate(request.inputs)
            ),
            logical_model=request.logical_model or _NAME,
            embedding_space=_NAME,
            provider=_NAME,
            provider_model=_NAME,
            deployment=_NAME,
            request_id=_NAME,
        )

    async def aclose(self) -> None:
        """Do nothing: the double holds no resource."""
