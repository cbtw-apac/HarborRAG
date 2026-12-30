"""In-memory fakes of the three label backfill ports.

Each fake raises ``HarborUnavailableError`` when its failure control is set, never an empty
value. The vector fake evaluates filters as ``QdrantMapper`` translates them, and never
changes a vector. The graph fake refuses labels of another tenant, and raises
``StorageNotFoundError`` for a read of a graph never written, as the adapter does.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TypedDict, Unpack

from harborrag_core.contracts.errors import HarborUnavailableError, StorageNotFoundError
from harborrag_core.indexing import FilterOperator, VectorFilter, VectorFilterCondition
from harborrag_core.ingestion.label_rules import require_tenant_labels
from harborrag_core.ingestion.labels import LABEL_SOURCE_KEY, LABEL_TENANT_KEY, SourceLabels
from harborrag_core.ingestion.states import GraphOwnershipScope
from harborrag_core.ports.labels import (
    NO_GRAPH_RECORDS,
    GraphLabelSelection,
    LabelPage,
    LabelSummary,
    SourceLabelCount,
    UnmappedConnection,
)
from harborrag_core.schemas.storage import StorageOperationContext

_STORE_DOWN = "in-memory store failure"
_GRAPH_NEVER_WRITTEN = "the tenant's graph does not exist"


class KnowledgeRecordFields(TypedDict, total=False):
    """Optional keys of ``InMemoryGraphLabels.add_knowledge_record``.

    Attributes:
        placeholder: Whether the record is a placeholder; None for unset.
        document_id: Document the record came from; None for a document-less record.
        document_version_id: Version the record came from.
        source_scope_id: Source scope of a document-less record.
        properties: Properties the record already carries.
    """

    placeholder: bool | None
    document_id: str | None
    document_version_id: str | None
    source_scope_id: str | None
    properties: Mapping[str, str] | None


@dataclass(frozen=True, slots=True)
class _Document:
    """A ``documents`` row as the backfill reads it."""

    document_id: str
    tenant_id: str
    connection_id: str
    source_scope_id: str
    labels: SourceLabels | None


@dataclass(frozen=True, slots=True)
class _Version:
    """A document version with the evidence points its manifest lists."""

    version_id: str
    tenant_id: str
    document_id: str
    active: bool
    evidence_point_ids: tuple[str, ...]


@dataclass(slots=True)
class InMemoryDocumentLabels:
    """In-memory ``DocumentLabelReaderPort``.

    Attributes:
        fail: When true, every call raises instead of answering.
        calls: Number of calls per method name.
    """

    fail: bool = False
    calls: Counter[str] = field(default_factory=Counter)
    _tenants: set[str] = field(default_factory=set)
    _documents: dict[tuple[str, str], _Document] = field(default_factory=dict)
    _versions: list[_Version] = field(default_factory=list)
    _builds: list[tuple[str, str, str]] = field(default_factory=list)
    _sources: dict[tuple[str, str], SourceLabels] = field(default_factory=dict)
    _scopes: list[tuple[str, str, str]] = field(default_factory=list)

    def add_tenant(self, tenant_id: str) -> None:
        """Add the tenant's ``tenants`` row; documents alone never make a tenant exist."""
        self._tenants.add(tenant_id)

    def add_source(self, connection_id: str, labels: SourceLabels) -> None:
        """Add the ``sources`` row that maps a connection to its labels."""
        self._sources[(labels.tenant_id, connection_id)] = labels

    def add_scope(self, tenant_id: str, source_scope_id: str, *, connection_id: str) -> None:
        """Add the ``source_scopes`` row of a scope the connection was ever ingested under."""
        self._scopes.append((tenant_id, connection_id, source_scope_id))

    def _scopes_of(self, source_id: str, docs: Sequence[_Document]) -> tuple[str, ...]:
        """Return the scopes of a source's documents and every scope of its connection."""
        registered = {
            scope
            for tenant_id, connection_id, scope in self._scopes
            if (labels := self._sources.get((tenant_id, connection_id))) is not None
            and labels.source_id == source_id
        }
        return tuple(sorted(registered | {doc.source_scope_id for doc in docs}))

    def add_document(
        self,
        tenant_id: str,
        document_id: str,
        *,
        connection_id: str,
        source_scope_id: str = "",
        labels: SourceLabels | None = None,
    ) -> None:
        """Add a document; ``labels=None`` is a document whose labels are NULL."""
        self._documents[(tenant_id, document_id)] = _Document(
            document_id, tenant_id, connection_id, source_scope_id, labels
        )

    def add_version(
        self,
        tenant_id: str,
        version_id: str,
        *,
        document_id: str,
        active: bool = False,
        evidence_point_ids: Sequence[str] = (),
    ) -> None:
        """Add a version of a document with the evidence points its manifest lists."""
        self._versions.append(
            _Version(version_id, tenant_id, document_id, active, tuple(evidence_point_ids))
        )

    def add_build(self, tenant_id: str, build_id: str, *, document_id: str) -> None:
        """Add a topology build of a document."""
        self._builds.append((tenant_id, build_id, document_id))

    def labels_of(self, tenant_id: str, document_id: str) -> SourceLabels | None:
        """Return a document's labels, None while they are NULL."""
        return self._documents[(tenant_id, document_id)].labels

    def _enter(self, method: str) -> None:
        self.calls[method] += 1
        if self.fail:
            raise HarborUnavailableError(_STORE_DOWN)

    async def tenant_exists(self, tenant_id: str) -> bool:
        """Return whether ``add_tenant`` added the tenant."""
        self._enter("tenant_exists")
        return tenant_id in self._tenants

    async def summary(self, tenant_id: str, *, source_ids: Collection[str] = ()) -> LabelSummary:
        """Count labelled documents per source and unmapped documents per connection."""
        self._enter("summary")
        owned = [doc for doc in self._documents.values() if doc.tenant_id == tenant_id]
        by_source: dict[str, list[_Document]] = {}
        labels_of_source: dict[str, SourceLabels] = {}
        unmapped: Counter[str] = Counter()
        for doc in owned:
            if doc.labels is None:
                unmapped[doc.connection_id] += 1
            elif not source_ids or doc.labels.source_id in source_ids:
                by_source.setdefault(doc.labels.source_id, []).append(doc)
                labels_of_source[doc.labels.source_id] = doc.labels
        sources = tuple(
            SourceLabelCount(
                labels=labels_of_source[source_id],
                documents=len(docs),
                source_scope_ids=self._scopes_of(source_id, docs),
            )
            for source_id, docs in sorted(by_source.items())
        )
        return LabelSummary(
            tenant_id=tenant_id,
            sources=sources,
            unmapped=tuple(
                UnmappedConnection(key, count) for key, count in sorted(unmapped.items())
            ),
        )

    async def page(
        self, tenant_id: str, source_id: str, *, after: str | None, limit: int
    ) -> LabelPage:
        """Return the next ``limit`` documents of a source after the cursor."""
        self._enter("page")
        ids = sorted(
            doc.document_id
            for doc in self._documents.values()
            if doc.tenant_id == tenant_id
            and doc.labels is not None
            and doc.labels.source_id == source_id
            and (after is None or doc.document_id > after)
        )[:limit]
        chosen = set(ids)
        versions = [
            version
            for version in self._versions
            if version.tenant_id == tenant_id and version.document_id in chosen
        ]
        active = [version for version in versions if version.active]
        return LabelPage(
            document_ids=tuple(ids),
            version_ids=tuple(sorted(version.version_id for version in versions)),
            active_version_ids=tuple(sorted(version.version_id for version in active)),
            build_ids=tuple(
                sorted(
                    build
                    for owner_tenant, build, owner in self._builds
                    if owner_tenant == tenant_id and owner in chosen
                )
            ),
            expected_points=sum(len(version.evidence_point_ids) for version in active),
        )

    async def fill_missing(self, tenant_id: str, *, limit: int) -> int:
        """Label up to ``limit`` NULL-label documents whose connection has a source."""
        self._enter("fill_missing")
        todo = sorted(
            doc.document_id
            for doc in self._documents.values()
            if doc.tenant_id == tenant_id
            and doc.labels is None
            and (tenant_id, doc.connection_id) in self._sources
        )[:limit]
        for document_id in todo:
            doc = self._documents[(tenant_id, document_id)]
            self._documents[(tenant_id, document_id)] = replace(
                doc, labels=self._sources[(tenant_id, doc.connection_id)]
            )
        return len(todo)


@dataclass(slots=True)
class _Point:
    """A stored point: an immutable vector and a mergeable payload."""

    vector: tuple[float, ...]
    payload: dict[str, object]


def _holds(payload: Mapping[str, object], field_name: str, wanted: Collection[object]) -> bool:
    """Match a payload field against any wanted value; a list field matches on any element."""
    if field_name not in payload:
        return False
    stored = payload[field_name]
    values = stored if isinstance(stored, list) else [stored]
    return any(value in wanted for value in values)


def _condition_holds(condition: VectorFilterCondition, payload: Mapping[str, object]) -> bool:
    """Evaluate one condition the way ``QdrantMapper.condition`` translates it.

    NOT_EQUALS and NOT_IN become a nested filter with only ``must_not``, so a point that
    lacks the field satisfies them.
    """
    value = condition.value
    match condition.operator:
        case FilterOperator.EQUALS:
            return _holds(payload, condition.field, [value])
        case FilterOperator.IN:
            return _holds(payload, condition.field, list(value))
        case FilterOperator.NOT_EQUALS:
            return not _holds(payload, condition.field, [value])
        case FilterOperator.NOT_IN:
            return not _holds(payload, condition.field, list(value))
        case _:
            raise ValueError(f"fake does not evaluate operator {condition.operator}")


def _filter_holds(filters: VectorFilter, payload: Mapping[str, object]) -> bool:
    """Return True when ``must`` all hold, ``should`` has one that holds, ``must_not`` none."""
    return (
        all(_condition_holds(item, payload) for item in filters.must)
        and (not filters.should or any(_condition_holds(item, payload) for item in filters.should))
        and not any(_condition_holds(item, payload) for item in filters.must_not)
    )


@dataclass(slots=True)
class InMemoryVectorPayloads:
    """In-memory ``VectorPayloadMaintenancePort``.

    Attributes:
        fail: When true, every call raises instead of answering.
        calls: Number of calls per method name.
    """

    fail: bool = False
    calls: Counter[str] = field(default_factory=Counter)
    _points: dict[tuple[str, str], dict[str, _Point]] = field(default_factory=dict)
    _set_payload_limit: int | None = None

    def add_point(
        self,
        tenant_id: str,
        index_name: str,
        point_id: str,
        *,
        vector: Sequence[float],
        payload: Mapping[str, object],
    ) -> None:
        """Add a point to a tenant's index; each tenant has its own collection."""
        self._points.setdefault((tenant_id, index_name), {})[point_id] = _Point(
            tuple(vector), dict(payload)
        )

    def fail_after(self, successful_set_payloads: int | None) -> None:
        """Let this many ``set_payload`` calls succeed, then raise on every later one.

        Models a store that goes down partway through a run: the call after the last
        successful one and all calls after it fail until the limit is cleared.

        Args:
            successful_set_payloads: Calls that succeed from now on; None removes the limit.
        """
        self._set_payload_limit = (
            None
            if successful_set_payloads is None
            else self.calls["set_payload"] + successful_set_payloads
        )

    def payload(self, tenant_id: str, index_name: str, point_id: str) -> dict[str, object]:
        """Return a copy of a point's payload."""
        return dict(self._points[(tenant_id, index_name)][point_id].payload)

    def vector(self, tenant_id: str, index_name: str, point_id: str) -> tuple[float, ...]:
        """Return a point's vector."""
        return self._points[(tenant_id, index_name)][point_id].vector

    def _matching(
        self, index_name: str, filters: VectorFilter, context: StorageOperationContext
    ) -> list[_Point]:
        key = (str(context.tenant_id), index_name)
        if key not in self._points:
            raise StorageNotFoundError(f"vector index {index_name!r} does not exist")
        collection = self._points[key]
        return [point for point in collection.values() if _filter_holds(filters, point.payload)]

    async def count_records(
        self, index_name: str, filters: VectorFilter, *, context: StorageOperationContext
    ) -> int:
        """Count the points that match the filter."""
        self.calls["count_records"] += 1
        if self.fail:
            raise HarborUnavailableError(_STORE_DOWN)
        return len(self._matching(index_name, filters, context))

    async def set_payload(
        self,
        index_name: str,
        filters: VectorFilter,
        payload: Mapping[str, str],
        *,
        context: StorageOperationContext,
    ) -> None:
        """Merge ``payload`` into every matching point; vectors stay as they are."""
        self.calls["set_payload"] += 1
        stopped = (
            self._set_payload_limit is not None
            and self.calls["set_payload"] > self._set_payload_limit
        )
        if self.fail or stopped:
            raise HarborUnavailableError(_STORE_DOWN)
        for point in self._matching(index_name, filters, context):
            point.payload.update(payload)


@dataclass(slots=True)
class _GraphRecord:
    """A graph node or relationship with the fields the label rules read.

    A knowledge record with no ``ownership_scope`` that is not a placeholder is in neither
    label group, as Cypher's three-valued logic leaves it in FalkorDB. ``target_build_id`` is
    the build of a topology edge's target, and a topology node's own build.
    """

    record_id: str
    ownership_scope: GraphOwnershipScope | None
    placeholder: bool | None
    document_id: str | None
    document_version_id: str | None
    source_scope_id: str | None
    build_id: str | None
    properties: dict[str, str]
    target_build_id: str | None = None

    @property
    def is_topology(self) -> bool:
        """Whether the record belongs to a topology build."""
        return self.build_id is not None

    @property
    def needs_labels(self) -> bool:
        """Whether rule GL requires all three labels: an owned, non-placeholder record."""
        if self.is_topology:
            return True
        return (
            self.ownership_scope is not None
            and self.ownership_scope != GraphOwnershipScope.TENANT
            and not self.placeholder
        )

    @property
    def needs_tenant_label_only(self) -> bool:
        """Whether rule GL gives the record the tenant label alone: TENANT-owned or placeholder."""
        if self.is_topology:
            return False
        return self.ownership_scope == GraphOwnershipScope.TENANT or bool(self.placeholder)

    @property
    def joins_two_builds(self) -> bool:
        """Whether the record is an edge from one build into another."""
        return self.target_build_id != self.build_id

    def lacks(self, wanted: Mapping[str, str]) -> bool:
        """Whether any wanted label is missing from the record or holds another value."""
        return any(self.properties.get(key) != value for key, value in wanted.items())

    def lacks_known_source(self, known_source_ids: Collection[str]) -> bool:
        """Whether the record needs all three labels and carries no known source label."""
        return self.needs_labels and self.properties.get(LABEL_SOURCE_KEY) not in known_source_ids


@dataclass(slots=True)
class InMemoryGraphLabels:
    """In-memory ``GraphLabelPort``.

    Attributes:
        fail: When true, every call raises instead of answering.
        calls: Number of calls per method name.
        missing_graphs: Tenants whose graph was never written. Every read for one raises
            ``StorageNotFoundError``; a stamp writes the graph, as FalkorDB's does.
    """

    fail: bool = False
    calls: Counter[str] = field(default_factory=Counter)
    missing_graphs: set[str] = field(default_factory=set)
    _records: dict[tuple[str, str], _GraphRecord] = field(default_factory=dict)

    def add_knowledge_record(
        self,
        tenant_id: str,
        record_id: str,
        *,
        ownership_scope: GraphOwnershipScope | None,
        **fields: Unpack[KnowledgeRecordFields],
    ) -> None:
        """Add a knowledge node or relation; ``fields`` are the optional keys of the record.

        An ``ownership_scope`` of None is a record written before graph schema v2.
        """
        self._records[(tenant_id, record_id)] = _GraphRecord(
            record_id,
            ownership_scope,
            fields.get("placeholder"),
            fields.get("document_id"),
            fields.get("document_version_id"),
            fields.get("source_scope_id"),
            None,
            dict(fields.get("properties") or {}),
        )

    def add_topology_record(
        self,
        tenant_id: str,
        record_id: str,
        *,
        build_id: str,
        target_build_id: str | None = None,
        properties: Mapping[str, str] | None = None,
    ) -> None:
        """Add a TopologyRecord node, or an edge, of a build.

        An edge's target is of ``target_build_id``, or of the edge's own build when None.
        """
        self._records[(tenant_id, record_id)] = _GraphRecord(
            record_id,
            None,
            None,
            None,
            None,
            None,
            build_id,
            dict(properties or {}),
            target_build_id or build_id,
        )

    def properties(self, tenant_id: str, record_id: str) -> dict[str, str]:
        """Return a copy of a record's label properties."""
        return dict(self._records[(tenant_id, record_id)].properties)

    def _enter(self, method: str) -> None:
        self.calls[method] += 1
        if self.fail:
            raise HarborUnavailableError(_STORE_DOWN)

    def _read(self, method: str, context: StorageOperationContext) -> None:
        """Enter a read; a tenant whose graph was never written raises not found."""
        self._enter(method)
        if str(context.tenant_id) in self.missing_graphs:
            raise StorageNotFoundError(_GRAPH_NEVER_WRITTEN)

    def _write(self, method: str, context: StorageOperationContext) -> None:
        """Enter a write, which writes the tenant's graph when it was missing."""
        self._enter(method)
        self.missing_graphs.discard(str(context.tenant_id))

    def _of_tenant(self, context: StorageOperationContext) -> list[_GraphRecord]:
        tenant_id = str(context.tenant_id)
        return [record for key, record in self._records.items() if key[0] == tenant_id]

    @staticmethod
    def _selected(record: _GraphRecord, selection: GraphLabelSelection) -> bool:
        if record.is_topology:
            return {record.build_id, record.target_build_id} <= set(selection.build_ids)
        if not record.needs_labels:
            return False
        of_selected_scope = record.source_scope_id in selection.source_scope_ids
        return record.document_version_id in selection.version_ids or (
            record.document_id is None and of_selected_scope
        )

    def _mislabelled(
        self, labels: SourceLabels, selection: GraphLabelSelection, context: StorageOperationContext
    ) -> list[_GraphRecord]:
        """Refuse another tenant's labels, then return the selected mislabelled records."""
        require_tenant_labels(labels, str(context.tenant_id))
        wanted = labels.payload()
        return [
            record
            for record in self._of_tenant(context)
            if self._selected(record, selection) and record.lacks(wanted)
        ]

    def _tenant_records_lacking_label(self, context: StorageOperationContext) -> list[_GraphRecord]:
        """Return the TENANT-owned and placeholder records without the context's tenant label."""
        tenant_label = {LABEL_TENANT_KEY: str(context.tenant_id)}
        return [
            record
            for record in self._of_tenant(context)
            if record.needs_tenant_label_only and record.lacks(tenant_label)
        ]

    async def count_mislabelled(
        self,
        labels: SourceLabels,
        selection: GraphLabelSelection,
        *,
        context: StorageOperationContext,
    ) -> int:
        """Count the selected records missing a label or carrying a different one."""
        self._read("count_mislabelled", context)
        return len(self._mislabelled(labels, selection, context))

    async def stamp(
        self,
        labels: SourceLabels,
        selection: GraphLabelSelection,
        *,
        context: StorageOperationContext,
    ) -> int:
        """Set the three label keys on the mislabelled selected records."""
        self._write("stamp", context)
        changed = self._mislabelled(labels, selection, context)
        for record in changed:
            record.properties.update(labels.payload())
        return len(changed)

    async def count_tenant_records_mislabelled(self, *, context: StorageOperationContext) -> int:
        """Count the TENANT-owned and placeholder records without the tenant label."""
        self._read("count_tenant_records_mislabelled", context)
        return len(self._tenant_records_lacking_label(context))

    async def stamp_tenant_records(self, *, context: StorageOperationContext) -> int:
        """Set the tenant label alone on the TENANT-owned and placeholder records lacking it."""
        self._write("stamp_tenant_records", context)
        changed = self._tenant_records_lacking_label(context)
        for record in changed:
            record.properties[LABEL_TENANT_KEY] = str(context.tenant_id)
        return len(changed)

    async def count_unlabelled(
        self,
        *,
        known_source_ids: Collection[str],
        reported: GraphLabelSelection = NO_GRAPH_RECORDS,
        context: StorageOperationContext,
    ) -> int:
        """Count the records with no known source label that ``reported`` does not select.

        An edge between two builds always counts. ``reported`` may name both builds from two
        selections, neither of which selected the edge.
        """
        self._read("count_unlabelled", context)
        return sum(
            1
            for record in self._of_tenant(context)
            if record.lacks_known_source(known_source_ids)
            and (record.joins_two_builds or not self._selected(record, reported))
        )
