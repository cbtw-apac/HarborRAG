"""Chat retrieval within the caller's checked scope, and evidence relevance filtering."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from harborrag_core.config_store import SettingsLevel
from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_runtime.sdk import RetrievalLane, RetrievalMode, RetrievalRequest

if TYPE_CHECKING:
    from harborrag_core.domain.identity import MemoryIdentity
    from harborrag_core.ports.config_store import ConfigProvider
    from harborrag_engine.chat.scope import RetrievalScope
    from harborrag_runtime.config.settings import RuntimeSettings
    from harborrag_runtime.contracts import RetrievalResponse
    from harborrag_runtime.memory import MemoryContext
    from harborrag_runtime.sdk import HarborRAG


def relevant_results(
    results: Sequence[RetrievalResult],
    *,
    minimum: float,
) -> tuple[RetrievalResult, ...]:
    """Drop results the lane did not judge similar enough to be worth showing.

    Filtering here rather than in the prompt builder is deliberate: the same
    tuple becomes the model's evidence *and* the caller's citations, so one
    gate keeps an answer from being reported as grounded in a document it
    never used.

    A result whose lane reported no relevance is kept. ``None`` means "this
    lane cannot say", not "this is a poor match", and discarding on absence
    would silently empty the context for any backend that does not score.
    """
    if minimum <= 0.0:
        return tuple(results)
    return tuple(
        result for result in results if result.relevance is None or result.relevance >= minimum
    )


async def chat_top_k(
    config: ConfigProvider | None, identity: MemoryIdentity, settings: RuntimeSettings
) -> int:
    """Return the ``retrieval.top_k`` override for the session's level, else the environment value.

    A provider that cannot load a never-cached tenant raises ``HarborUnavailableError``.

    Args:
        config: Runtime settings provider; ``None`` uses the environment value.
        identity: Session whose project, else tenant, is the settings level.
        settings: Process settings holding ``chat_retrieval_top_k``.

    Returns:
        Passages chat retrieval returns.
    """
    if config is None:
        return settings.chat_retrieval_top_k
    effective = await config.effective(identity.tenant_id, _settings_level(identity))
    override = effective.override("retrieval.top_k")
    return override if isinstance(override, int) else settings.chat_retrieval_top_k


async def chat_rerank(config: ConfigProvider | None, identity: MemoryIdentity) -> bool:
    """Return whether ``retrieval.rerank`` is on for the session's level.

    A provider that cannot load a never-cached tenant raises ``HarborUnavailableError``.

    Args:
        config: Runtime settings provider; ``None`` never reranks.
        identity: Session whose project, else tenant, is the settings level.

    Returns:
        Whether chat retrieval reranks its passages.
    """
    if config is None:
        return False
    effective = await config.effective(identity.tenant_id, _settings_level(identity))
    return effective.override("retrieval.rerank") is True


def _settings_level(identity: MemoryIdentity) -> SettingsLevel:
    """Return the project level when the session has a project, else the tenant level."""
    if identity.project_id:
        return SettingsLevel("project", project_id=identity.project_id)
    return SettingsLevel("tenant")


async def search_documents(
    runtime: HarborRAG,
    context: MemoryContext,
    *,
    scope: RetrievalScope,
    top_k: int,
    rerank: bool,
) -> RetrievalResponse:
    """Search the current question flat, within the turn's scope, reranking as asked.

    Args:
        runtime: The runtime whose retrieval facade searches.
        context: The turn's memory context; its standalone query is searched.
        scope: The caller's access, already narrowed to the turn's projects and
            connections, and the evidence filters with the source scopes.
        top_k: Passages to return, from 1 to 100.
        rerank: Whether the passages are reordered by the rerank model.

    Returns:
        The passages the caller may read.
    """
    return await runtime.retrieval.search(
        RetrievalRequest(
            access=scope.access,
            query=context.standalone_query,
            top_k=top_k,
            filters=dict(scope.filters),
            lane=RetrievalLane.HYBRID,
            observe_graph=False,
            mode=RetrievalMode.FLAT,
            rerank=rerank,
        )
    )
