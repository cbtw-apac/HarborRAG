"""A passage reads the same from ``POST /v1/search`` and ``GET /v1/evidence/{evidence_id}``.

The app runs over the canary search world, so every response passes the real retrieval
engine, the final check and the response schemas.
"""

from __future__ import annotations

import pytest
from app_test_access import bearer, canary_admin, canary_client

from harborrag_core.security.canary_corpus import CANARY_CORPUS
from harborrag_runtime.testing.acl_world import canary_search_world

pytestmark = [
    pytest.mark.graybox,
    pytest.mark.acl,
    pytest.mark.filterwarnings("ignore:Payload indexes have no effect:UserWarning"),
]

QUERY = " ".join(source.canary for source in CANARY_CORPUS.sources)
"""Names every canary, so the search finds whatever its key may read."""
RANK_FIELDS = frozenset({"score", "relevance"})
"""What only a search hit says: how the passage ranks for the query."""


@pytest.mark.asyncio
async def test_evidence_describes_a_passage_as_its_search_hit_does() -> None:
    """Every hit of hr.user reads back by its ID with the same fields and values.

    The world's vector payloads leave out an empty ``source_element_ids``, which a stored
    payload keeps, so the comparison adds it to the hit's locator.

    Mutants killed: the evidence read naming its title and locator outside ``citation``; a
    search hit without ``section_path``; a field added to one of the two responses only.
    """
    async with (
        canary_search_world() as world,
        canary_client(world, admin=canary_admin(world)) as client,
    ):
        headers = bearer(world.keys["hr.user"])
        search = await client.post("/v1/search", json={"query": QUERY}, headers=headers)
        assert search.status_code == 200, search.text
        hits = search.json()["items"]
        assert hits, "the search found no passage to compare"

        for hit in hits:
            evidence = await client.get(f"/v1/evidence/{hit['evidence_id']}", headers=headers)
            assert evidence.status_code == 200, evidence.text
            passage = {name: value for name, value in hit.items() if name not in RANK_FIELDS}
            passage["citation"]["locator"].setdefault("source_element_ids", [])
            assert evidence.json() == passage
