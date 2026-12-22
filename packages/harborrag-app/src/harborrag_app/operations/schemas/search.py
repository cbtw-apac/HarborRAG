"""Request and response schemas of ``POST /v1/search``.

Imports no web framework. The body names no caller and no tenant: both come from the key
check, so a field that would name either is refused as unknown.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, StringConstraints, field_validator

from harborrag_app.operations.schemas.chat import Filter, ProjectRef
from harborrag_app.operations.schemas.common import ApiModel, VerbatimText
from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_core.schemas.ids import RESOURCE_ID_PATTERN
from harborrag_core.security.citation_links import safe_citation_locator

MAX_NARROWING_IDS = 20
"""The most projects, and the most sources, one search may name."""

SourceRef = Annotated[
    str, StringConstraints(min_length=1, max_length=128, pattern=RESOURCE_ID_PATTERN)
]
"""A source ID, as ``sources.id`` holds it."""


class SearchRequest(ApiModel):
    """``POST /v1/search`` body."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"query": "Which runbooks describe the Kubernetes rollback procedure?"},
                {"query": "release checklist", "top_k": 5, "lane": "sparse"},
            ]
        }
    )

    query: VerbatimText = Field(min_length=1, max_length=2000)
    project_ids: list[ProjectRef] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_NARROWING_IDS,
        description="Search only these projects; one outside the key's grants answers 404. "
        "Leave the field out to search the whole scope; an empty list answers 422",
    )
    source_ids: list[SourceRef] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_NARROWING_IDS,
        description="Search only these sources; one outside the key's grants answers 404. "
        "Leave the field out to search the whole scope; an empty list answers 422",
    )
    filters: Filter | None = Field(
        default=None,
        description="Conditions on indexed evidence fields, combined with and; they only "
        "narrow. A connection condition, an or, or a nested filter answers 422; narrow with "
        "project_ids and source_ids instead",
    )
    top_k: int = Field(default=10, ge=1, le=50, description="Passages to return")
    lane: Literal["dense", "sparse", "hybrid"] = Field(
        default="hybrid", description="Dense vectors, sparse terms, or both fused"
    )

    @field_validator("query")
    @classmethod
    def refuse_blank_query(cls, value: str) -> str:
        """Refuse a query of whitespace only, keeping any other query verbatim."""
        if not value.strip():
            raise ValueError("query must contain text")
        return value

    @field_validator("project_ids", "source_ids")
    @classmethod
    def refuse_repeated_ids(cls, value: list[str] | None) -> list[str] | None:
        """Refuse a list that names the same ID twice."""
        if value is not None and len(set(value)) != len(value):
            raise ValueError("name each ID once")
        return value


class SearchCitation(ApiModel):
    """Where a passage comes from."""

    title: str | None = Field(description="Title of the passage's document, when it has one")
    locator: dict[str, object] = Field(
        description="Where in the document the passage sits, such as its page or line range. "
        "Its uri, when present, is the http or https source page without query or fragment"
    )


class SearchHit(ApiModel):
    """One passage the key may read."""

    evidence_id: str
    document_id: str
    document_version_id: str = Field(description="The document's active version")
    score: float = Field(description="Rank score; compare it only within one response")
    relevance: float | None = Field(
        description="How similar the passage is to the query, 0 to 1; null when the lane cannot say"
    )
    text: VerbatimText
    section_path: list[str] = Field(description="Headings from the document root to the passage")
    citation: SearchCitation

    @classmethod
    def from_result(cls, result: RetrievalResult) -> Self:
        """Build a hit from a passage the final check kept, which always names its version.

        Args:
            result: A passage of a search's response.

        Returns:
            The hit, whose locator keeps only a safe source page and whose title is
            ``None`` when the document has none.
        """
        metadata = result.metadata
        title, section_path = metadata.get("document_title"), metadata.get("section_path")
        return cls(
            evidence_id=result.id,
            document_id=str(metadata["document_id"]),
            document_version_id=str(metadata["document_version_id"]),
            score=result.score,
            relevance=result.relevance,
            text=result.text,
            section_path=section_path if isinstance(section_path, list) else [],
            citation=SearchCitation(
                title=title if isinstance(title, str) and title else None,
                locator=safe_citation_locator(metadata.get("citation_locator")),
            ),
        )


class SearchResponse(ApiModel):
    """The passages the key may read, best first."""

    items: list[SearchHit]
