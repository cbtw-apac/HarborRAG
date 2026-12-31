"""Generate one answer and account for each model call, including interrupted streams."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing

from harborrag_core.contracts.errors import (
    ChatModelUnavailableError,
    HarborConnectionError,
    HarborUnavailableError,
)
from harborrag_core.domain.identity import MemoryIdentity
from harborrag_core.models.chat import HarborChatResponse
from harborrag_core.models.errors import HarborModelError
from harborrag_core.ports.conversation import new_message_id
from harborrag_runtime.memory.usage import ModelCall, record_model_usage

from .citations import CitationNumbering
from .completion import AnswerDelta, Completion, CompletionUsage
from .options import ChatExecutionOptions
from .preparation import ChatTurnResources, PreparedTurn
from .query_scope import ScopeCheck

MODEL_FAILURES = (HarborModelError, HarborConnectionError, HarborUnavailableError)


class AnswerGeneration:
    """Accumulate the displayed text and usage of one admitted turn."""

    def __init__(
        self,
        resources: ChatTurnResources,
        prepared: PreparedTurn,
        identity: MemoryIdentity,
        options: ChatExecutionOptions,
        check: ScopeCheck | None,
    ) -> None:
        """Bind the model request and scope decision to this turn."""
        self._resources = resources
        self._prepared = prepared
        self._identity = identity
        self._options = options
        self._check = check
        self._refusal = check.refusal if check is not None else None
        self._call: ModelCall | None = None
        self._pieces: list[str] = []
        self.numbering = CitationNumbering(
            () if self._refusal is not None else prepared.results,
            allowed_source_scopes=prepared.allowed_source_scopes,
        )

    @property
    def answer_tokens(self) -> int | None:
        """Completion tokens for the answer alone, when reported."""
        return self._call.usage.completion_tokens if self._call is not None else None

    async def deltas(self) -> AsyncGenerator[AnswerDelta, None]:
        """Yield the exact text to persist, renumbering markers across model chunks.

        Raises:
            ChatModelUnavailableError: The answer provider failed.
        """
        try:
            async with aclosing(self._text()) as source:
                async for text in source:
                    piece = self.numbering.feed(text)
                    if piece:
                        self._pieces.append(piece)
                        yield AnswerDelta(piece)
        except MODEL_FAILURES as exc:
            raise ChatModelUnavailableError("The chat model is unavailable") from exc
        tail = self.numbering.finish()
        if tail:
            self._pieces.append(tail)
            yield AnswerDelta(tail)

    async def _text(self) -> AsyncGenerator[str, None]:
        if self._refusal is not None:
            yield self._refusal
            return
        chat = self._resources.runtime().chat
        request = self._prepared.request
        if not self._options.streaming:
            response = await chat.complete(request, prompt=self._options.system)
            self._call = ModelCall.from_response(response)
            await record_model_usage(self._resources.usage, self._identity, self._call)
            yield response.text
            return

        stream = chat.stream(request, prompt=self._options.system)
        last_chunk = None
        usage = None
        cost = None
        finish_reason = None
        try:
            async for chunk in stream:
                last_chunk = chunk
                if chunk.usage is not None:
                    usage = chunk.usage
                if chunk.estimated_cost_usd is not None:
                    cost = chunk.estimated_cost_usd
                if chunk.finish_reason is not None:
                    finish_reason = chunk.finish_reason
                if chunk.text_delta:
                    yield chunk.text_delta
        finally:
            # A cancelled or failed call can already have incurred a charge.
            self._call = ModelCall.from_stream(
                last_chunk, usage=usage, estimated_cost_usd=cost, finish_reason=finish_reason
            )
            try:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
            finally:
                await record_model_usage(self._resources.usage, self._identity, self._call)

    def completion(self, trace_id: str) -> Completion:
        """Build the final answer once all deltas have been consumed.

        Raises:
            ChatModelUnavailableError: No displayable text was produced.
        """
        text = "".join(self._pieces)
        if not text.strip():
            raise ChatModelUnavailableError("The chat model returned no answer")
        calls: list[HarborChatResponse | ModelCall | None] = []
        if self._check is not None:
            calls.append(self._check.response)
        if self._refusal is None:
            # None represents an executed call whose provider omitted usage.
            calls.append(self._call)
        return Completion(
            completion_id=new_message_id(),
            session_id=self._identity.session_id,
            trace_id=trace_id,
            mode=self._options.mode,
            answer=text,
            citations=self.numbering.citations(),
            usage=_usage(self._options, calls, citations_dropped=self.numbering.dropped),
        )


def _usage(
    options: ChatExecutionOptions,
    calls: Sequence[HarborChatResponse | ModelCall | None],
    *,
    citations_dropped: int,
) -> CompletionUsage:
    """Total the tokens and cost of the turn's model calls; ``cost_usd`` is ``None`` when one is unpriced."""
    costs = [call.estimated_cost_usd if call is not None else None for call in calls]
    reported = [call.usage for call in calls if call is not None]
    return CompletionUsage(
        mode=options.mode,
        steps=1,
        prompt_tokens=sum(usage.prompt_tokens for usage in reported),
        completion_tokens=sum(usage.completion_tokens for usage in reported),
        reasoning_tokens=sum(usage.reasoning_tokens or 0 for usage in reported),
        citations_dropped=citations_dropped,
        cost_usd=None if None in costs else sum(cost for cost in costs if cost is not None),
    )
