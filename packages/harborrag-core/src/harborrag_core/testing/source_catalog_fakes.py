"""An in-memory source catalog over the canary corpus, for tests and the canary world.

It lists what the SQL catalog lists for the same corpus: one row per source the caller's
scope reaches, ordered and filtered the same way. People and documents are synthetic.
"""

from __future__ import annotations

from collections import Counter

from harborrag_core.chunking import ConnectorType
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.source_catalog import ReadableSource, SourceCatalogQuery
from harborrag_core.security.access_rules import in_scope
from harborrag_core.security.canary_corpus import (
    CanaryCorpus,
    CanarySource,
    canary_project_id,
    canary_source_id,
    canary_source_scope_id,
)

CORPUS_CONNECTOR_TYPE = ConnectorType.LOCAL.value
"""Connector of every corpus source, as the canary world's points carry it."""


class CorpusSourceCatalog:
    """Source catalog over a canary corpus, cut to each caller's scope.

    Each corpus source is one source scope, ``canary_source_scope_id``, whose documents all
    carry the source's labels. Every corpus document is published, so a source counts all
    of its documents. No source has a scan or a summary policy.

    Args:
        corpus: Projects, sources and documents to list.
    """

    def __init__(self, corpus: CanaryCorpus) -> None:
        documents = Counter(document.source_key for document in corpus.documents)
        listed = (_readable(corpus, source, documents[source.key]) for source in corpus.sources)
        self._sources = tuple(sorted(listed, key=_listing_order))

    async def list_readable_sources(
        self, request: SourceCatalogQuery
    ) -> tuple[ReadableSource, ...]:
        """Return the sources of the request's tenant that its caller's scope reaches.

        A missing scope reaches nothing. The scope, connector and cursor filters and the
        limit select the rows as the SQL catalog does.

        Args:
            request: The tenant, caller, filters, cursor and row limit.

        Returns:
            The selected sources, ordered by source scope and then labels.
        """
        scope = request.access.scope
        if scope is None:
            return ()
        selected = [
            source
            for source in self._sources
            if source.labels is not None
            and source.labels.tenant_id == request.tenant_id
            and in_scope(scope, source.labels)
            and _matches(source, request)
        ]
        return tuple(selected[: request.limit])


def _readable(corpus: CanaryCorpus, source: CanarySource, documents: int) -> ReadableSource:
    """Return the catalog row of one corpus source holding ``documents`` documents."""
    project = corpus.project(source.project_key)
    scope_id = canary_source_scope_id(source.key)
    return ReadableSource(
        source_scope_id=scope_id,
        connector_type=CORPUS_CONNECTOR_TYPE,
        display_name=f"{CORPUS_CONNECTOR_TYPE} · {scope_id}",
        active_document_count=documents,
        entity_summaries="disabled",
        labels=SourceLabels(
            project.tenant_id,
            str(canary_project_id(project.key)),
            str(canary_source_id(source.key)),
        ),
    )


def _listing_order(source: ReadableSource) -> tuple[str, str, str]:
    """Order rows by source scope, then project and source label."""
    labels = source.labels
    if labels is None:
        return (source.source_scope_id, "", "")
    return (source.source_scope_id, labels.project_id, labels.source_id)


def _matches(source: ReadableSource, request: SourceCatalogQuery) -> bool:
    """Tell whether a row passes the request's scope, connector and cursor filters."""
    if request.source_scope_ids and source.source_scope_id not in request.source_scope_ids:
        return False
    if request.connector_types and source.connector_type not in request.connector_types:
        return False
    after = request.after_source_scope_id
    if after is None:
        return True
    if request.after_labels is None:
        return source.source_scope_id > after
    return _listing_order(source) > (after, *request.after_labels)
