"""The corpus access basis of a retrieval request."""

from __future__ import annotations

from typing import TYPE_CHECKING

from harborrag_core.security import CorpusMode, corpus_mode_for_tenant

if TYPE_CHECKING:
    from harborrag_runtime.config.settings import RuntimeSettings


def corpus_mode_for(settings: RuntimeSettings, tenant_id: str) -> CorpusMode:
    """Return the corpus mode a request for ``tenant_id`` reads on.

    Args:
        settings: Runtime settings.
        tenant_id: Tenant the request is scoped to.

    Returns:
        ``settings.corpus_access_mode`` for the configured shared tenant, or for any
        tenant when the shared tenant is ``*``; else ``source_acl``.
    """
    return corpus_mode_for_tenant(
        settings.corpus_access_mode, settings.corpus_shared_tenant_id, tenant_id
    )
