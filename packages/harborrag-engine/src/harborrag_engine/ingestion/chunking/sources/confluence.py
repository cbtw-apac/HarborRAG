from __future__ import annotations

import json
from dataclasses import replace

from harborrag_core.contracts.chunking import TokenCounter

from ..config import ChunkingProfile
from ..schemas import ChunkingRequest, ChunkUnit
from ..transforms import DocumentStructureSegmenter
from .validation import validate_confluence_chunk

# Stamped on every document at admission and read back only from the canonical
# document (reindex), so a per-chunk copy is dead weight.
_DOCUMENT_ONLY_FIELDS = frozenset({"processing_profile"})
# The page's owner and contributors are added to table, text and code chunks by the
# record factory, so the copy every chunk gets from provenance leaves them out.
_PAGE_PEOPLE_FIELDS = frozenset({"page_owner", "page_contributors"})


class ConfluenceChunkingStrategy:
    """Enrich canonical page units with Confluence structural identity."""

    name = "confluence"
    version = "5"
    record_validator = staticmethod(validate_confluence_chunk)

    def __init__(self, token_counter: TokenCounter) -> None:
        self._segmenter = DocumentStructureSegmenter(token_counter)

    def create_units(
        self,
        request: ChunkingRequest,
        profile: ChunkingProfile,
    ) -> tuple[ChunkUnit, ...]:
        """Enrich structural document units with Confluence provenance."""

        provenance = {
            key: value
            for key, value in request.document.provenance.extra.items()
            if key not in _DOCUMENT_ONLY_FIELDS and key not in _PAGE_PEOPLE_FIELDS
        }
        page_id = (
            provenance.get("page_id")
            or provenance.get("content_id")
            or request.document.provenance.record_id
        )
        units = self._segmenter.segment(request.document, profile)
        output: list[ChunkUnit] = []
        for unit in units:
            path = json.dumps(
                unit.structural_path,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            metadata = {
                **provenance,
                **unit.metadata,
                "page_id": page_id,
                "page_title": request.document.title,
                "heading_path": unit.structural_path,
            }
            role_tokens = frozenset(unit.role.casefold().replace("_", ".").split("."))
            unique_role = unit.role in {"table", "code", "figure", "caption"} or (
                "comment" in role_tokens
            )
            output.append(
                replace(
                    unit,
                    anchor=f"page:{page_id}/heading:{path}/{unit.anchor}",
                    merge_group=(
                        f"page:{page_id}:{unit.role}:{unit.anchor}"
                        if unique_role
                        else f"page:{page_id}:heading:{path}:{unit.role}"
                    ),
                    hard_boundary_before=unique_role,
                    hard_boundary_after=unique_role,
                    metadata=metadata,
                )
            )
        return tuple(output)
