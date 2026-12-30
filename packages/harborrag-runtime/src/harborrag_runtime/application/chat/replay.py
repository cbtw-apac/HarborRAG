"""Durable duplicate suppression for paid completion requests.

A retry with the same ``Idempotency-Key`` and the same body within 24 hours gets the
stored completion back without a second model call. The key is scoped to the caller's
tenant and end user, and a completion that cites a document its caller can no longer read
is not replayed.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from harborrag_core.contracts.errors import (
    CompletionInProgressError,
    HarborConflictError,
    HarborConnectionError,
    HarborValidationError,
)
from harborrag_core.observability.log_events import FailureKind, log_failure
from harborrag_core.ports.completion_requests import CompletionRequestStore
from harborrag_core.schemas.ids import DocumentId
from harborrag_runtime.memory.messages import AnswerReader, CitedDocument

from .completion import Completion, RetrievalFound, TurnCompleted, TurnEvent

logger = logging.getLogger("harborrag.runtime.application.chat.replay")


class _StoredCitations(BaseModel):
    """The part of a stored completion body that decides whether it may be replayed.

    Attributes:
        citations: The answer's citations; empty for a body in an older format without any.
    """

    citations: list[CitedDocument] = []


async def check_replay(body: str, reader: AnswerReader) -> None:
    """Refuse to replay a stored completion that cites a document its caller cannot read now.

    A body in an older format without citations passes, because the transport refuses its
    format.

    Args:
        body: The stored completion, claimed under the reader's scope fingerprint.
        reader: The caller as a reader of stored answers.

    Raises:
        HarborValidationError: A cited document was removed or left the caller's scope, or
            the citations do not tell which documents they cite (field ``Idempotency-Key``).
        HarborAuthorizationUnavailableError: The permission store could not be read.
    """
    cited = _cited_documents(body)
    if cited is None or not cited <= await reader.lookup(reader.scope, cited):
        raise HarborValidationError(
            "The answer stored for this Idempotency-Key cites a document you can no longer read; "
            "use a new key",
            {"field": "Idempotency-Key"},
        )


def _cited_documents(body: str) -> frozenset[DocumentId] | None:
    """Return the documents a stored completion cites, or ``None`` when it does not tell."""
    try:
        citations = _StoredCitations.model_validate_json(body).citations
    except ValidationError:
        return None
    return frozenset(citation.document_id for citation in citations)


@dataclass(slots=True)
class CompletionAttempt:
    """One request's claim on its idempotency key, from claim to finish or release.

    Attributes:
        store: Where claims and stored completions live.
        tenant_id: Tenant of the caller; the key is scoped to it.
        user_id: End user of the caller; the key is scoped to it too.
        key: The request's ``Idempotency-Key``; None when the caller sent none.
        request_hash: Hash of the request body, which a reused key must match.
        claimed: Whether this attempt holds the claim and must finish or release it.
    """

    store: CompletionRequestStore
    tenant_id: str
    user_id: str
    key: str | None
    request_hash: str
    claimed: bool = False

    async def claim(self) -> str | None:
        """Claim the key; return the stored completion body when it already answered.

        Returns:
            The stored completion body, or None when this attempt now holds the claim
            or the request has no key.

        Raises:
            HarborValidationError: The key was used with a different body (field
                ``Idempotency-Key``).
            CompletionInProgressError: The first request with the key is still running.
            HarborConflictError: The first request failed; a new key is needed.
        """
        if self.key is None:
            return None
        claim = await self.store.claim_completion(
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            key=self.key,
            request_hash=self.request_hash,
        )
        if claim.status == "completed" and claim.result_json is not None:
            return claim.result_json
        if claim.status == "conflict":
            raise HarborValidationError(
                "Idempotency-Key was already used with a different request",
                {"field": "Idempotency-Key"},
            )
        if claim.status == "in_progress":
            raise CompletionInProgressError(
                "The first request with this Idempotency-Key is still being answered"
            )
        if claim.status != "claimed":
            raise HarborConflictError(
                "The request with this Idempotency-Key failed; use a new key to retry"
            )
        self.claimed = True
        return None

    async def settle(self, events: AsyncGenerator[TurnEvent, None]) -> Completion:
        """Run the turn, giving the key back on a failure before any model call and spending it after.

        The turn yields ``RetrievalFound`` after every read and check it makes before its
        first model call, so a failure until then (a store or retrieval outage, a busy
        session, a refused request, a caller that went away) leaves the key reusable. From
        then on a model may have been paid for, and a failure records the key as failed.

        Args:
            events: The turn's events, closed when this returns.

        Returns:
            The turn's completion.

        Raises:
            HarborConnectionError: The turn ended without its answer.
        """
        spent = False
        try:
            async with contextlib.aclosing(events):
                async for event in events:
                    if isinstance(event, RetrievalFound):
                        spent = True
                    elif isinstance(event, TurnCompleted):
                        return event.completion
        except BaseException:
            await (self.finish() if spent else self.release())
            raise
        await self.finish()
        raise HarborConnectionError("The chat turn ended without its answer")

    async def relay(
        self, events: AsyncGenerator[TurnEvent, None]
    ) -> AsyncGenerator[TurnEvent, None]:
        """Forward the turn's events live, spending or releasing the key the same way ``settle`` does.

        Unlike ``settle``, which drains every event internally and returns only the
        finished ``Completion``, this yields each event as it happens, so a caller framing
        them as server-sent events can relay ``AnswerDelta`` as the model answers instead
        of only once it is done. The completion is stored before its ``TurnCompleted``
        event is yielded, so storage still happens even when the caller stops reading
        right after it.

        Args:
            events: The turn's events, closed when this returns.

        Raises:
            HarborConnectionError: The turn ended without its answer.
        """
        spent = False
        done = False
        try:
            async with contextlib.aclosing(events):
                async for event in events:
                    if isinstance(event, TurnCompleted):
                        await self.finish(
                            event.completion.body(), session_id=event.completion.session_id
                        )
                        done = True
                    yield event
                    # The preview can be abandoned before either model call. Only
                    # resuming the turn after retrieval can incur a charge.
                    if isinstance(event, RetrievalFound):
                        spent = True
        except BaseException:
            if not done:
                await (self.finish() if spent else self.release())
            raise
        if not done:
            await self.finish()
            raise HarborConnectionError("The chat turn ended without its answer")

    async def release(self) -> None:
        """Give the key back after a refusal that came before any model call.

        Marking such a claim failed would spend the key on work that produced
        nothing, and the only way past a failed claim is a new key.
        """
        if not self.claimed or self.key is None:
            return
        try:
            await self.store.release_completion(
                tenant_id=self.tenant_id,
                user_id=self.user_id,
                key=self.key,
                request_hash=self.request_hash,
            )
        except Exception as error:  # noqa: BLE001 - a stranded claim must not mask the real error
            log_failure(
                logger,
                "chat.completion_claim_release_failed",
                error,
                FailureKind.UNEXPECTED,
                tenant_id=self.tenant_id,
            )
        finally:
            self.claimed = False

    async def finish(self, body: str | None = None, *, session_id: str | None = None) -> None:
        """Store the completion body, or record a failure when ``body`` is ``None``."""
        if not self.claimed or self.key is None:
            return
        try:
            await self.store.finish_completion(
                tenant_id=self.tenant_id,
                user_id=self.user_id,
                key=self.key,
                request_hash=self.request_hash,
                response_json=body,
                session_id=session_id,
            )
        except Exception as error:  # noqa: BLE001 - never discard an already paid-for result
            log_failure(
                logger,
                "chat.completion_replay_save_failed",
                error,
                FailureKind.UNEXPECTED,
                tenant_id=self.tenant_id,
                session_id=session_id,
            )
        finally:
            self.claimed = False
