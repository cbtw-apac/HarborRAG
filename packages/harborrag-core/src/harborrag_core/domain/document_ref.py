"""The document a retrieved chunk comes from, defined once for MCP tools and chat.

Every chunk a tool returns carries a ``DocumentRef`` with the same fixed keys. A value that is
unknown is ``None`` and still serialized, never omitted, so a client can cite, link and group
without a second call. Values come from the vector payload; a payload indexed before the keys
existed is completed by one batched lookup per call (see ``DocumentRefResolver`` in the engine).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, runtime_checkable

from harborrag_core.security.citation_links import safe_citation_uri

DOCUMENT_REF_KEYS: tuple[str, ...] = (
    "document_id",
    "document_version_id",
    "document_kind",
    "title",
    "source_key",
    "source_type",
    "connection_id",
    "project_id",
    "url",
    "parent_document_id",
    "page",
    "section_path",
    "updated_at",
)
"""The fixed keys of a serialized document reference, in output order."""


@dataclass(frozen=True, slots=True)
class DocumentRef:
    """Where one chunk comes from.

    Attributes:
        document_id: Stable across versions.
        document_version_id: The version the chunk was indexed from.
        document_kind: ``jira_issue``, ``attachment``, ``confluence_page``, ``local_file``...
        title: Display title of the document.
        source_key: Native key in the source system, such as a Jira issue key.
        source_type: Connector type, such as ``jira``.
        connection_id: Connection the document was ingested through.
        project_id: Source scope the document belongs to.
        url: Deep link to the source item; for an attachment, its parent item. Only a safe
            http or https page, without query credentials (see ``safe_citation_uri``).
        parent_document_id: Set for attachments, the document they hang from.
        page: First page of the chunk inside the document, when the source has pages.
        section_path: Headings from the document root to the chunk.
        updated_at: Source last-modified time of that version, ISO-8601.
    """

    document_id: str
    document_version_id: str
    document_kind: str | None = None
    title: str | None = None
    source_key: str | None = None
    source_type: str | None = None
    connection_id: str | None = None
    project_id: str | None = None
    url: str | None = None
    parent_document_id: str | None = None
    page: int | None = None
    section_path: tuple[str, ...] = ()
    updated_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize with every key present, unknown values as ``None``."""
        return {
            "document_id": self.document_id,
            "document_version_id": self.document_version_id,
            "document_kind": self.document_kind,
            "title": self.title,
            "source_key": self.source_key,
            "source_type": self.source_type,
            "connection_id": self.connection_id,
            "project_id": self.project_id,
            "url": self.url,
            "parent_document_id": self.parent_document_id,
            "page": self.page,
            "section_path": list(self.section_path),
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class DocumentRefDraft:
    """A reference read from one payload or chunk, before any lookup completes it.

    Attributes:
        ref: What the payload carried; absent values are ``None``.
        parent_source_key: The source item the document is attached to, when it is an
            attachment. Lets the lookup resolve ``parent_document_id`` in the same query.
    """

    ref: DocumentRef
    parent_source_key: str | None = None

    @property
    def needs_lookup(self) -> bool:
        """Whether a payload value that the document table can supply is missing."""
        ref = self.ref
        return (
            ref.document_kind is None
            or ref.source_key is None
            or ref.source_type is None
            or ref.connection_id is None
            or ref.project_id is None
            or (self.parent_source_key is not None and ref.parent_document_id is None)
        )


@dataclass(frozen=True, slots=True)
class DocumentIdentity:
    """What the document table knows about one document.

    Attributes:
        document_id: The document.
        connector_type: Connector that ingested it.
        connection_id: Connection it came through.
        source_scope_id: Source scope it belongs to.
        source_item_id: Native key in the source system.
        source_item_to_document: Documents of the same connection by ``source_item_id``,
            so an attachment's parent resolves without a second query.
    """

    document_id: str
    connector_type: str
    connection_id: str
    source_scope_id: str
    source_item_id: str
    source_item_to_document: Mapping[str, str] = field(default_factory=dict)


@runtime_checkable
class DocumentIdentityLookup(Protocol):
    """One batched read of the document table, scoped to a tenant."""

    async def document_identities(
        self,
        tenant_id: str,
        document_ids: Sequence[str],
        parent_source_keys: Sequence[str] = (),
    ) -> Mapping[str, DocumentIdentity]:
        """Return the identity of each requested document of ``tenant_id``.

        A document of another tenant is absent from the result, never returned.
        ``source_item_to_document`` of each identity maps the requested parent keys that
        exist under the same connection to their document ids.
        """
        ...


def complete_ref(draft: DocumentRefDraft, identity: DocumentIdentity | None) -> DocumentRef:
    """Fill the ``None`` slots of a draft from the document table; payload values win."""
    ref = draft.ref
    if identity is None:
        return ref
    parent = ref.parent_document_id
    if parent is None and draft.parent_source_key is not None:
        parent = identity.source_item_to_document.get(draft.parent_source_key)
    return replace(
        ref,
        source_type=ref.source_type or identity.connector_type,
        connection_id=ref.connection_id or identity.connection_id,
        project_id=ref.project_id or identity.source_scope_id,
        source_key=ref.source_key or identity.source_item_id,
        parent_document_id=parent,
    )


def draft_from_payload(payload: Mapping[str, Any]) -> DocumentRefDraft:
    """Read a reference from an evidence vector payload.

    Legacy payloads lack some keys; those stay ``None`` for the resolver to fill.
    """
    locator = payload.get("citation_locator")
    page = locator.get("page_start") if isinstance(locator, Mapping) else None
    return _draft(
        document_id=payload.get("document_id"),
        document_version_id=payload.get("document_version_id"),
        document_kind=payload.get("document_kind"),
        title=payload.get("document_title"),
        source_key=payload.get("issue_key") or payload.get("source_item_id"),
        source_type=payload.get("connector_type"),
        connection_id=payload.get("connection_id"),
        project_id=payload.get("source_scope_id"),
        url=payload.get("web_url"),
        page=page,
        section_path=payload.get("section_path"),
        updated_at=payload.get("last_modified"),
        parent_source_key=payload.get("parent_source_item_id"),
    )


def draft_from_chunk(chunk: Any) -> DocumentRefDraft:
    """Read a reference from a canonical ``ChunkRecord``.

    Mirrors ``draft_from_payload`` field for field, so a chunk read from the artifact store
    and the same chunk read from the vector payload give the same reference.
    """
    metadata = chunk.metadata
    return _draft(
        document_id=str(chunk.document_id),
        document_version_id=str(chunk.document_version_id),
        document_kind=chunk.document_kind.value,
        title=chunk.hierarchy.document_title,
        source_key=metadata.get("issue_key") or chunk.source_item_id,
        source_type=chunk.connector_type.value,
        connection_id=chunk.connection_id,
        project_id=chunk.source_scope_id,
        url=metadata.get("web_url"),
        page=chunk.citation_locator.page_start,
        section_path=chunk.hierarchy.section_path,
        updated_at=metadata.get("updated_at") or metadata.get("source_updated_at"),
        parent_source_key=metadata.get("parent_source_item_id"),
    )


def _draft(**values: Any) -> DocumentRefDraft:
    parent_source_key = _text(values.pop("parent_source_key"))
    section_path = values.pop("section_path") or ()
    page = values.pop("page")
    url = safe_citation_uri(values.pop("url"))
    ref = DocumentRef(
        document_id=str(values.pop("document_id")),
        document_version_id=str(values.pop("document_version_id")),
        page=page if isinstance(page, int) and not isinstance(page, bool) else None,
        section_path=tuple(str(part) for part in section_path),
        url=url,
        **{key: _text(value) for key, value in values.items()},
    )
    return DocumentRefDraft(ref, parent_source_key)


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text.strip() else None
