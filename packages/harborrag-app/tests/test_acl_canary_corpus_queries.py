"""The canary corpus against the search request the reset checks it with."""

from __future__ import annotations

import pytest

from harborrag_app.operations.schemas.search import SearchRequest
from harborrag_core.security.canary_corpus import CANARY_CORPUS, canary_documents

pytestmark = [pytest.mark.unit, pytest.mark.acl]


def test_every_corpus_document_fits_a_search_query() -> None:
    """The reset searches for each document with its whole text as the query.

    A longer document would fail every reset after the old keys are revoked. Mutant
    killed: a corpus document past the request's limit, which is read from the model.
    """
    limit = SearchRequest.model_json_schema()["properties"]["query"]["maxLength"]
    sources = (*CANARY_CORPUS.sources, *CANARY_CORPUS.extra_sources)

    too_long = {
        f"{source.key}/{document.name}": len(document.text)
        for source in sources
        for document in canary_documents(source)
        if len(document.text) > limit
    }

    assert too_long == {}
