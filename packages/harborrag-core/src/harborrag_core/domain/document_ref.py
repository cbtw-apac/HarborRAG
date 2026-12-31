"""The document a retrieved chunk comes from, defined once for MCP tools and chat.

Every chunk a tool returns carries a ``DocumentRef`` with the same fixed keys. A value that is
unknown is ``None`` and still serialized, never omitted, so a client can cite, link and group
without a second call. Search reads the vector payload. Evidence and context reads use
canonical chunk artifacts. The engine can fill missing source identities in one batch.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from harborrag_core.security.citation_links import safe_citation_uri

if TYPE_CHECKING:
    from harborrag_core.chunking import ChunkRecord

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
        url: Deep link to the source item: the SharePoint ``web_url`` when present, otherwise
            the chunk's citation locator ``uri`` (Jira, Confluence, GitHub...). Only a safe
            http or https page, without query credentials (see ``safe_citation_uri``).
        parent_document_id: Set for attachments, the document they hang from. ``None`` when the
            caller may not read that document.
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
            ref.source_key is None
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
        source_item_to_document: Documents of the same connector and connection by ``source_item_id``,
            so an attachment's parent resolves without a second query.
    """

    document_id: str
    connector_type: str
    connection_id: str
    source_scope_id: str
    source_item_id: str
    source_item_to_document: Mapping[str, str] = field(default_factory=dict)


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


def normalize_section_path(value: object) -> tuple[str, ...]:
    """Return nonblank headings, treating a legacy plain string as a single heading.

    Older projections also stored the repr of a list. Ignore that ambiguous format
    and malformed optional values so one bad path cannot fail a batch.
    """
    if isinstance(value, str):
        value = () if value.lstrip().startswith("[") else (value,)
    if not isinstance(value, list | tuple):
        return ()
    return tuple(part.strip() for part in value if isinstance(part, str) and part.strip())


def draft_from_payload(
    payload: Mapping[str, object], *, storage_hosts: frozenset[str] = frozenset()
) -> DocumentRefDraft:
    """Read a reference from a vector payload after validating its document and version IDs.

    Args:
        payload: Payload of one evidence point.
        storage_hosts: ``object_store_hosts`` of the deployment, whose links are never shown.

    Returns:
        What the payload carries about its document.
    """
    locator = payload.get("citation_locator")
    if not isinstance(locator, Mapping):
        locator = {}
    page = locator.get("page_start")
    ref = DocumentRef(
        document_id=str(payload["document_id"]),
        document_version_id=str(payload["document_version_id"]),
        document_kind=_text(payload.get("document_kind")),
        title=_text(payload.get("document_title")),
        source_key=_text(payload.get("issue_key")) or _text(payload.get("source_item_id")),
        source_type=_text(payload.get("connector_type")),
        connection_id=_text(payload.get("connection_id")),
        project_id=_text(payload.get("source_scope_id")),
        url=(
            safe_citation_uri(payload.get("web_url"), storage_hosts=storage_hosts)
            or safe_citation_uri(locator.get("uri"), storage_hosts=storage_hosts)
        ),
        page=page if isinstance(page, int) and not isinstance(page, bool) else None,
        section_path=normalize_section_path(payload.get("section_path")),
        updated_at=_text(payload.get("last_modified")),
    )
    return DocumentRefDraft(ref, _text(payload.get("parent_source_item_id")))


def draft_from_chunk(
    chunk: ChunkRecord, *, storage_hosts: frozenset[str] = frozenset()
) -> DocumentRefDraft:
    """Read the document identity and citation from the same immutable chunk as the text.

    Args:
        chunk: Canonical chunk whose document is described.
        storage_hosts: ``object_store_hosts`` of the deployment, whose links are never shown.

    Returns:
        What the chunk carries about its document.
    """
    metadata = chunk.metadata
    ref = DocumentRef(
        document_id=chunk.document_id,
        document_version_id=chunk.document_version_id,
        document_kind=chunk.document_kind.value,
        title=_text(chunk.hierarchy.document_title),
        source_key=_text(metadata.get("issue_key")) or chunk.source_item_id,
        source_type=chunk.connector_type.value,
        connection_id=chunk.connection_id,
        project_id=chunk.source_scope_id,
        url=(
            safe_citation_uri(metadata.get("web_url"), storage_hosts=storage_hosts)
            or safe_citation_uri(chunk.citation_locator.uri, storage_hosts=storage_hosts)
        ),
        page=chunk.citation_locator.page_start,
        section_path=normalize_section_path(chunk.hierarchy.section_path),
        updated_at=_text(metadata.get("updated_at")) or _text(metadata.get("source_updated_at")),
    )
    return DocumentRefDraft(ref, _text(metadata.get("parent_source_item_id")))


def _text(value: object) -> str | None:
    if not isinstance(value, str | int) or isinstance(value, bool):
        return None
    text = str(value)
    return text if text.strip() else None
