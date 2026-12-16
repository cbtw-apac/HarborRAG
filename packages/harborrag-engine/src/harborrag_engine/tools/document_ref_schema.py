"""Output schema of the document reference every returned chunk carries.

One definition for ``vector_search``, ``fetch_evidence`` and ``get_document_context``, matching
``harborrag_core.domain.document_ref.DocumentRef``. Every key is required; an unknown value is
``null``, never omitted.
"""

from __future__ import annotations

from harborrag_core.domain.document_ref import DOCUMENT_REF_KEYS

_NULLABLE_TEXT = {"type": ["string", "null"]}

DOCUMENT_REF_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": list(DOCUMENT_REF_KEYS),
    "properties": {
        "document_id": {"type": "string", "minLength": 1},
        "document_version_id": {"type": "string", "minLength": 1},
        "document_kind": _NULLABLE_TEXT,
        "title": _NULLABLE_TEXT,
        "source_key": _NULLABLE_TEXT,
        "source_type": _NULLABLE_TEXT,
        "connection_id": _NULLABLE_TEXT,
        "project_id": _NULLABLE_TEXT,
        "url": _NULLABLE_TEXT,
        "parent_document_id": _NULLABLE_TEXT,
        "page": {"type": ["integer", "null"]},
        "section_path": {"type": "array", "items": {"type": "string"}},
        "updated_at": _NULLABLE_TEXT,
    },
    "additionalProperties": False,
}
# A result built outside the retrieval service (an in-process fake) has no reference to show.
NULLABLE_DOCUMENT_REF_SCHEMA: dict[str, object] = {"anyOf": [DOCUMENT_REF_SCHEMA, {"type": "null"}]}
