"""Response schema of ``GET /v1/evidence/{evidence_id}``.

A passage has the fields of a search hit, without its rank. Imports no web framework. The
citation locator passes ``safe_citation_locator`` here too, so a reader that forgot it still
shows no signature, credential, ``s3://`` or ``file://`` link.
"""

from __future__ import annotations

from typing import Self

from pydantic import Field

from harborrag_app.operations.schemas.common import ApiModel, VerbatimText
from harborrag_app.operations.schemas.search import SearchCitation
from harborrag_core.contracts.reader import EvidenceReadItem
from harborrag_core.security.citation_links import safe_citation_locator


class EvidenceOut(ApiModel):
    """One passage the key may read, read by its ID, with a search hit's fields."""

    evidence_id: str = Field(description="The passage's ID, as a search hit's evidence_id")
    document_id: str
    document_version_id: str = Field(description="The document's active version")
    text: VerbatimText
    section_path: list[str] = Field(description="Headings from the document root to the passage")
    citation: SearchCitation

    @classmethod
    def from_item(cls, item: EvidenceReadItem) -> Self:
        """Build the response from a chunk the final check kept.

        Args:
            item: An available evidence item, which always names its text and version.

        Returns:
            The passage, whose locator keeps only a safe source page.
        """
        text, document_id, version_id = item.text, item.document_id, item.document_version_id
        if text is None or document_id is None or version_id is None:
            raise ValueError(f"evidence {item.chunk_id} is {item.availability}")
        return cls(
            evidence_id=item.chunk_id,
            document_id=document_id,
            document_version_id=version_id,
            text=text,
            section_path=list(item.section_path),
            citation=SearchCitation(
                title=item.document_title,
                locator=safe_citation_locator(item.citation_locator),
            ),
        )
