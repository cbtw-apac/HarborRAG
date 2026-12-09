"""An embedding client double whose vectors depend only on the input text.

Test support only: nothing in production imports this module. A vector depends on the
length of its input alone, so the same text always gets the same vector and no model or
network is involved.
"""

from __future__ import annotations

from types import SimpleNamespace

from harborrag_core.models.embed import EmbeddingInput, HarborEmbedRequest


class DeterministicEmbedClient:
    """Embedding client that maps each input to ``(len(input), 1.0, 0.5)`` and records it.

    Under cosine similarity, texts longer than a query rank lower the longer they are, and
    texts of equal length tie.

    Attributes:
        inputs: Every input embedded, in call order.
        requests: Every request passed to ``aembed``, in call order.
    """

    inputs: list[EmbeddingInput]
    requests: list[HarborEmbedRequest]

    def __init__(self) -> None:
        self.inputs = []
        self.requests = []

    async def aembed(self, *, request: HarborEmbedRequest) -> SimpleNamespace:
        """Record ``request`` and return one three-dimension vector per input.

        Args:
            request: Inputs to embed; only their lengths are read.

        Returns:
            An object whose ``embeddings`` hold each input's ``index`` and ``value``, in
            input order.
        """
        self.requests.append(request)
        self.inputs.extend(request.inputs)
        return SimpleNamespace(
            embeddings=tuple(
                SimpleNamespace(index=index, value=(float(len(text)), 1.0, 0.5))
                for index, text in enumerate(request.inputs)
            )
        )
