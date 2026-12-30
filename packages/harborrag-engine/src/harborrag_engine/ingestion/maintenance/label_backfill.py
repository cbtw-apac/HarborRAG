"""Label backfill that copies PostgreSQL's labels onto existing points and graph records.

PostgreSQL is the canonical record. The backfill only sets payload keys and graph properties
in place: it never embeds and never changes a point ID, a vector or a version. Logs carry
IDs and counts only, and the resume cursor reaches the caller through ``on_page`` alone.

Typical usage example:

    backfill = SourceLabelBackfill(documents=documents, vectors=vectors, graph=graph)
    report = await backfill.run(LabelBackfillRequest("tenant-1", BackfillMode.VERIFY))
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import astuple, dataclass, field, replace
from enum import StrEnum
from typing import assert_never

from harborrag_core.indexing import FilterOperator, VectorFilter, VectorFilterCondition
from harborrag_core.ingestion.labels import LABEL_SOURCE_KEY, SourceLabels
from harborrag_core.ports.labels import (
    DocumentLabelReaderPort,
    GraphLabelPort,
    GraphLabelSelection,
    LabelPage,
    LabelSummary,
    SourceLabelCount,
    UnmappedConnection,
    VectorPayloadMaintenancePort,
)
from harborrag_core.storage import StorageOperationContext
from harborrag_engine.ingestion.projections.vector import EVIDENCE_INDEX

logger = logging.getLogger("harborrag.engine.ingestion.maintenance.label_backfill")

EXCLUDED_STORES: tuple[str, ...] = (
    "derived_vectors",
    "entity_summaries",
    "conversation_memory",
    "harbor_entities",
)
"""Stores the backfill does not label; the report names them for the operator."""

_MIN_BATCH_SIZE = 1
_MAX_BATCH_SIZE = 5_000
_DEFAULT_BATCH_SIZE = 500
_OPERATION_KIND = "label_backfill"
_PAGE_EVENT = "labels.backfill_page"
_SCOPE_EVENT = "labels.backfill_scope"
_TENANT_RECORDS_EVENT = "labels.backfill_tenant_records"
_DOCUMENT_ID_KEY = "document_id"
_DOCUMENT_VERSION_ID_KEY = "document_version_id"


class BackfillMode(StrEnum):
    """What a backfill run does.

    DRY_RUN counts and writes nothing. APPLY fills NULL labels in PostgreSQL, labels the
    stores, then verifies. VERIFY counts and checks every gap without writing.
    """

    DRY_RUN = "dry_run"
    APPLY = "apply"
    VERIFY = "verify"


@dataclass(frozen=True, slots=True)
class LabelBackfillRequest:
    """One backfill run over one tenant.

    Attributes:
        tenant_id: Tenant whose documents, points and graph records are covered; not blank.
        mode: Count only, label then verify, or verify only.
        source_ids: ``sources.id`` values to cover; empty covers every labelled source.
        batch_size: Documents per page and per PostgreSQL fill, from 1 to 5,000.
        after_document: Resume after this document ID; needs exactly one source ID.
    """

    tenant_id: str
    mode: BackfillMode
    source_ids: tuple[str, ...] = ()
    batch_size: int = _DEFAULT_BATCH_SIZE
    after_document: str | None = None

    def __post_init__(self) -> None:
        """Coerce the mode to ``BackfillMode`` and reject invalid fields.

        A plain string mode becomes its enum member, so it cannot skip the checks that
        compare by identity. An unknown mode, a blank tenant, a batch size out of range
        and a cursor without exactly one source are rejected.
        """
        object.__setattr__(self, "mode", BackfillMode(self.mode))
        if not self.tenant_id.strip():
            raise ValueError("tenant_id must not be blank")
        if not _MIN_BATCH_SIZE <= self.batch_size <= _MAX_BATCH_SIZE:
            raise ValueError(f"batch_size must be between {_MIN_BATCH_SIZE} and {_MAX_BATCH_SIZE}")
        if self.after_document is not None and len(self.source_ids) != 1:
            raise ValueError("after_document needs exactly one source ID")


@dataclass(frozen=True, slots=True)
class PageProgress:
    """Progress after one page, for the caller to show and to resume from.

    Each source first reports its scope-owned graph records, before its first page, with
    ``after`` None and no points. A source's events add up to its report row.

    Attributes:
        tenant_id: Tenant of the run.
        source_id: Source the page belongs to.
        after: Last document ID of the page; pass it as ``after_document`` to resume.
            None for the source's scope-owned records, which have no cursor.
        points_updated: Points the page labelled.
        graph_updated: Graph records the page labelled.
        mode: Pass that produced the page: APPLY, or VERIFY for the verify pass that
            closes an APPLY run.
    """

    tenant_id: str
    source_id: str
    after: str | None
    points_updated: int
    graph_updated: int
    mode: BackfillMode


@dataclass(frozen=True, slots=True)
class SourceBackfillRow:
    """What the run counted and changed for one source.

    Attributes:
        source_id: ``sources.id`` of the source.
        project_id: ``projects.id`` of the project that owns the source.
        documents: Labelled documents of the source in PostgreSQL.
        pages: Pages of documents read.
        points_mislabelled: Points missing one of the source's labels or carrying another.
        points_updated: Points APPLY labelled.
        graph_mislabelled: Must-label graph records missing a label or carrying another.
        graph_updated: Graph records APPLY labelled.
        points_expected: Points the ACTIVE versions' manifests list; None outside VERIFY.
        points_labelled: ACTIVE versions' points that carry the labels; None outside VERIFY.
        last_document_id: Last document read, the cursor to resume from; None if none.
    """

    source_id: str
    project_id: str
    documents: int
    pages: int
    points_mislabelled: int
    points_updated: int
    graph_mislabelled: int
    graph_updated: int
    points_expected: int | None
    points_labelled: int | None
    last_document_id: str | None


@dataclass(frozen=True, slots=True)
class LabelBackfillReport:
    """Outcome of one backfill run; it passes only when it has no gap.

    An APPLY report holds the counts of the VERIFY pass that closes the run, with the
    APPLY pass's updates and PostgreSQL fills copied in. Only a run without a source
    filter verifies the whole tenant. A run limited to named sources checks those
    sources only. It leaves the two tenant-wide counts None and lists unmapped
    documents without counting them as gaps.

    Attributes:
        tenant_id: Tenant of the run.
        mode: Mode the run was asked for.
        sources: One row per source, in source ID order.
        unmapped: The tenant's documents with NULL labels, by connection ID; gaps only
            in a run without a source filter.
        documents_filled: Documents whose NULL labels APPLY filled in PostgreSQL.
        unlabelled_points: The tenant's evidence points with no known source label; None
            in a dry run and in a run limited to named sources.
        unlabelled_graph_records: The tenant's must-label graph records with no known
            source label that no source's ``graph_mislabelled`` counts, such as those of a
            document PostgreSQL no longer has; None in a dry run and in a run limited to
            named sources.
        source_ids: Sources the run was limited to; empty for a run over the tenant.
        sources_without_documents: Named source IDs with no labelled document in
            PostgreSQL, such as a mistyped ID; each one is a gap.
        excluded_stores: Stores the backfill does not label.
        tenant_records_mislabelled: The tenant's TENANT-owned and placeholder graph
            records without the tenant label; None in a run limited to named sources.
        tenant_records_updated: Those records APPLY gave the tenant label.
    """

    tenant_id: str
    mode: BackfillMode
    sources: tuple[SourceBackfillRow, ...]
    unmapped: tuple[UnmappedConnection, ...]
    documents_filled: int
    unlabelled_points: int | None
    unlabelled_graph_records: int | None
    source_ids: tuple[str, ...] = ()
    sources_without_documents: tuple[str, ...] = ()
    excluded_stores: tuple[str, ...] = EXCLUDED_STORES
    tenant_records_mislabelled: int | None = None
    tenant_records_updated: int = 0

    @property
    def gaps(self) -> tuple[str, ...]:
        """Every reason the run fails, such as ``unmapped:ghost`` or ``points:src_x 2/3``.

        The other forms are ``no_documents:<source>``,
        ``points_mislabelled:<source> <count>``, ``graph_mislabelled:<source> <count>``,
        ``graph_mislabelled:tenant_records <count>``, ``unlabelled_points:<count>`` and
        ``unlabelled_graph_records:<count>``. Mislabelled counts are gaps only in a
        verified report, never in a dry run. Unmapped documents are gaps only in a run
        without a source filter, like the other tenant-wide checks.
        """
        found = (
            [] if self.source_ids else [f"unmapped:{item.connection_id}" for item in self.unmapped]
        )
        found.extend(f"no_documents:{source_id}" for source_id in self.sources_without_documents)
        for row in self.sources:
            found.extend(_source_gaps(row))
        if self.mode is not BackfillMode.DRY_RUN and self.tenant_records_mislabelled:
            found.append(f"graph_mislabelled:tenant_records {self.tenant_records_mislabelled}")
        if self.unlabelled_points:
            found.append(f"unlabelled_points:{self.unlabelled_points}")
        if self.unlabelled_graph_records:
            found.append(f"unlabelled_graph_records:{self.unlabelled_graph_records}")
        return tuple(found)

    @property
    def passed(self) -> bool:
        """Whether the run found no gap."""
        return not self.gaps


def _source_gaps(row: SourceBackfillRow) -> list[str]:
    """Return a verified row's gaps; a dry-run row has none."""
    if row.points_expected is None:
        return []
    found = []
    if row.points_labelled != row.points_expected:
        found.append(f"points:{row.source_id} {row.points_labelled}/{row.points_expected}")
    if row.points_mislabelled:
        found.append(f"points_mislabelled:{row.source_id} {row.points_mislabelled}")
    if row.graph_mislabelled:
        found.append(f"graph_mislabelled:{row.source_id} {row.graph_mislabelled}")
    return found


@dataclass(frozen=True, slots=True)
class _Run:
    """One pass's request, its tenant's storage context and what it found mislabelled.

    Attributes:
        request: The run's request, in the mode of this pass.
        context: Storage context of the request's tenant.
        mislabelled: Selections in which the pass counted a mislabelled graph record.
    """

    request: LabelBackfillRequest
    context: StorageOperationContext
    mislabelled: list[GraphLabelSelection] = field(default_factory=list)

    @property
    def writes(self) -> bool:
        """Whether this pass labels the stores."""
        return self.request.mode is BackfillMode.APPLY

    @property
    def verifies(self) -> bool:
        """Whether this pass compares labelled points with the manifests."""
        return self.request.mode is BackfillMode.VERIFY


@dataclass(frozen=True, slots=True)
class _Counts:
    """Counts of one page, or the sum over a source."""

    pages: int = 0
    points_mislabelled: int = 0
    points_updated: int = 0
    graph_mislabelled: int = 0
    graph_updated: int = 0
    points_expected: int = 0
    points_labelled: int = 0

    def __add__(self, other: _Counts) -> _Counts:
        """Add two counts field by field."""
        return _Counts(*(a + b for a, b in zip(astuple(self), astuple(other), strict=True)))


def _condition(field: str, operator: FilterOperator, value: object) -> VectorFilterCondition:
    return VectorFilterCondition(field=field, operator=operator, value=value)


class SourceLabelBackfill:
    """Label a tenant's existing evidence points and graph records from PostgreSQL.

    Sources are walked in source ID order and their documents in pages. A page's points
    or records are written only after a count finds one of them mislabelled, so a rerun
    writes nothing and an interrupted run resumes safely. Every store failure propagates.
    A read of a missing evidence collection, or of a graph that was never written, raises
    ``StorageNotFoundError`` in every mode. This class creates neither store, because
    every write follows a count on the same store. A caller that wants a missing
    evidence collection created provisions it before an APPLY run.

    A run without a source filter also counts, and in APPLY labels, the tenant's
    TENANT-owned and placeholder graph records, once per pass. They get the tenant label
    only, and their counts are reported at tenant level, never in a source's row.

    Args:
        documents: Reads labels and pages from PostgreSQL and fills NULL labels.
        vectors: Payload-only maintenance of the evidence collection.
        graph: Label maintenance of the graph store.
        on_page: Called after every page with the cursor to resume from.
    """

    def __init__(
        self,
        *,
        documents: DocumentLabelReaderPort,
        vectors: VectorPayloadMaintenancePort,
        graph: GraphLabelPort,
        on_page: Callable[[PageProgress], None] | None = None,
    ) -> None:
        self._documents = documents
        self._vectors = vectors
        self._graph = graph
        self._on_page = on_page

    async def run(self, request: LabelBackfillRequest) -> LabelBackfillReport:
        """Count, label or verify the request's sources.

        APPLY fills NULL labels in PostgreSQL, labels both stores, then runs one VERIFY
        pass over the whole of every source and returns its report with the updates.
        Only a run without a source filter also checks the whole tenant for unlabelled
        points and graph records.

        Args:
            request: Tenant, mode, sources, page size and resume cursor.

        Returns:
            The report; it has not passed when it lists any gap.
        """
        match request.mode:
            case BackfillMode.APPLY:
                return await self._apply(request)
            case BackfillMode.DRY_RUN | BackfillMode.VERIFY:
                return await self._pass(request)
            case _:
                assert_never(request.mode)

    async def _apply(self, request: LabelBackfillRequest) -> LabelBackfillReport:
        """Fill PostgreSQL, label the stores, then verify from the first document."""
        filled = await self._fill_missing(request)
        applied = await self._pass(request)
        verified = await self._pass(replace(request, mode=BackfillMode.VERIFY, after_document=None))
        return _with_apply_counts(verified, applied, filled)

    async def _fill_missing(self, request: LabelBackfillRequest) -> int:
        """Fill NULL document labels in batches until none is left to fill."""
        filled = 0
        while batch := await self._documents.fill_missing(
            request.tenant_id, limit=request.batch_size
        ):
            filled += batch
        return filled

    async def _pass(self, request: LabelBackfillRequest) -> LabelBackfillReport:
        """Walk every selected source once; check the whole tenant only without a filter."""
        run = _Run(
            request,
            StorageOperationContext.system(request.tenant_id, operation_kind=_OPERATION_KIND),
        )
        summary = await self._documents.summary(request.tenant_id, source_ids=request.source_ids)
        tenant_mislabelled, tenant_updated = None, 0
        if not request.source_ids:
            tenant_mislabelled, tenant_updated = await self._label_tenant_records(run)
        entries = sorted(summary.sources, key=lambda entry: entry.labels.source_id)
        rows = [await self._source(run, entry) for entry in entries]
        unlabelled_points = unlabelled_graph_records = None
        if run.verifies and not request.source_ids:
            unlabelled_points, unlabelled_graph_records = await self._unlabelled(run, summary)
        return LabelBackfillReport(
            tenant_id=request.tenant_id,
            mode=request.mode,
            sources=tuple(rows),
            unmapped=summary.unmapped,
            documents_filled=0,
            unlabelled_points=unlabelled_points,
            unlabelled_graph_records=unlabelled_graph_records,
            source_ids=request.source_ids,
            sources_without_documents=_sources_without_documents(request, summary),
            tenant_records_mislabelled=tenant_mislabelled,
            tenant_records_updated=tenant_updated,
        )

    async def _label_tenant_records(self, run: _Run) -> tuple[int, int]:
        """Count the tenant's TENANT-owned and placeholder records lacking the tenant label.

        In APPLY, also give them the tenant label. Logs the counts only.

        Args:
            run: The pass.

        Returns:
            The records lacking the label, and the records APPLY labelled.
        """
        mislabelled = await self._graph.count_tenant_records_mislabelled(context=run.context)
        updated = 0
        if run.writes and mislabelled:
            updated = await self._graph.stamp_tenant_records(context=run.context)
        logger.info(
            _TENANT_RECORDS_EVENT,
            extra={
                "tenant_id": run.request.tenant_id,
                "graph_mislabelled": mislabelled,
                "graph_updated": updated,
            },
        )
        return mislabelled, updated

    async def _source(self, run: _Run, entry: SourceLabelCount) -> SourceBackfillRow:
        """Label or count the source's scope-owned records, then its documents page by page."""
        labels = entry.labels
        scope = GraphLabelSelection(source_scope_ids=entry.source_scope_ids)
        mislabelled, updated = await self._label_graph(run, labels, scope)
        self._report_scope(run, labels.source_id, updated)
        total = _Counts(graph_mislabelled=mislabelled, graph_updated=updated)
        cursor = run.request.after_document
        while True:
            page = await self._documents.page(
                run.request.tenant_id,
                labels.source_id,
                after=cursor,
                limit=run.request.batch_size,
            )
            if not page.document_ids:
                break
            counts = await self._page(run, labels, page)
            total += counts
            cursor = page.next_after
            self._report_page(run, labels.source_id, page, counts)
        return _row(entry, total, run=run, last_document_id=cursor)

    async def _page(self, run: _Run, labels: SourceLabels, page: LabelPage) -> _Counts:
        """Label or count one page's points and graph records."""
        points_mislabelled, points_updated = await self._label_points(run, labels, page)
        selection = GraphLabelSelection(version_ids=page.version_ids, build_ids=page.build_ids)
        graph_mislabelled, graph_updated = await self._label_graph(run, labels, selection)
        expected = labelled = 0
        if run.verifies:
            expected = page.expected_points
            labelled = await self._labelled_points(run, labels, page)
        return _Counts(
            pages=1,
            points_mislabelled=points_mislabelled,
            points_updated=points_updated,
            graph_mislabelled=graph_mislabelled,
            graph_updated=graph_updated,
            points_expected=expected,
            points_labelled=labelled,
        )

    async def _label_points(
        self, run: _Run, labels: SourceLabels, page: LabelPage
    ) -> tuple[int, int]:
        """Return the page's mislabelled points and, in APPLY, the points it labelled."""
        in_page = _condition(_DOCUMENT_ID_KEY, FilterOperator.IN, list(page.document_ids))
        differs = [
            _condition(key, FilterOperator.NOT_EQUALS, value)
            for key, value in labels.payload().items()
        ]
        mislabelled = await self._vectors.count_records(
            EVIDENCE_INDEX, VectorFilter(must=[in_page], should=differs), context=run.context
        )
        if not run.writes or not mislabelled:
            return mislabelled, 0
        await self._vectors.set_payload(
            EVIDENCE_INDEX, VectorFilter(must=[in_page]), labels.payload(), context=run.context
        )
        return mislabelled, mislabelled

    async def _label_graph(
        self, run: _Run, labels: SourceLabels, selection: GraphLabelSelection
    ) -> tuple[int, int]:
        """Return the selected mislabelled records and, in APPLY, the records stamped.

        A selection that holds a mislabelled record is noted on ``run``.
        """
        mislabelled = await self._graph.count_mislabelled(labels, selection, context=run.context)
        if mislabelled:
            run.mislabelled.append(selection)
        if not run.writes or not mislabelled:
            return mislabelled, 0
        return mislabelled, await self._graph.stamp(labels, selection, context=run.context)

    async def _labelled_points(self, run: _Run, labels: SourceLabels, page: LabelPage) -> int:
        """Count the points of the page's ACTIVE versions that carry every label."""
        if not page.active_version_ids:
            return 0
        must = [
            _condition(_DOCUMENT_VERSION_ID_KEY, FilterOperator.IN, list(page.active_version_ids)),
            *(
                _condition(key, FilterOperator.EQUALS, value)
                for key, value in labels.payload().items()
            ),
        ]
        return await self._vectors.count_records(
            EVIDENCE_INDEX, VectorFilter(must=must), context=run.context
        )

    async def _unlabelled(self, run: _Run, summary: LabelSummary) -> tuple[int, int]:
        """Count the tenant's points and must-label records with no known source label.

        Runs only without a source filter, so ``summary`` lists every labelled source
        of the tenant and each of them counts as known. With no known source, every
        point of the collection is counted with no filter, so no empty list reaches
        the store.

        A graph record that a source of the pass already counted as mislabelled is left
        out. Only selections with such a record are left out, so a record goes uncounted
        here only when its source's row has a gap.

        Args:
            run: The VERIFY pass.
            summary: The pass's unfiltered summary.

        Returns:
            The unlabelled points, and the unlabelled graph records.
        """
        known = sorted(entry.labels.source_id for entry in summary.sources)
        unknown_source = VectorFilter(
            must=[_condition(LABEL_SOURCE_KEY, FilterOperator.NOT_IN, known)] if known else []
        )
        points = await self._vectors.count_records(
            EVIDENCE_INDEX, unknown_source, context=run.context
        )
        records = await self._graph.count_unlabelled(
            known_source_ids=known, reported=_merged(run.mislabelled), context=run.context
        )
        return points, records

    def _report_scope(self, run: _Run, source_id: str, graph_updated: int) -> None:
        """Log the scope-owned stamp's count and hand ``on_page`` an event with no cursor."""
        logger.info(
            _SCOPE_EVENT,
            extra={
                "tenant_id": run.request.tenant_id,
                "source_id": source_id,
                "graph_updated": graph_updated,
            },
        )
        if self._on_page is not None:
            self._on_page(
                PageProgress(
                    tenant_id=run.request.tenant_id,
                    source_id=source_id,
                    after=None,
                    points_updated=0,
                    graph_updated=graph_updated,
                    mode=run.request.mode,
                )
            )

    def _report_page(self, run: _Run, source_id: str, page: LabelPage, counts: _Counts) -> None:
        """Log the page's counts and hand its cursor to ``on_page``; the log never has it."""
        logger.info(
            _PAGE_EVENT,
            extra={
                "tenant_id": run.request.tenant_id,
                "source_id": source_id,
                "documents_count": len(page.document_ids),
                "points_updated": counts.points_updated,
                "graph_updated": counts.graph_updated,
            },
        )
        if self._on_page is not None:
            self._on_page(
                PageProgress(
                    tenant_id=run.request.tenant_id,
                    source_id=source_id,
                    after=page.next_after,
                    points_updated=counts.points_updated,
                    graph_updated=counts.graph_updated,
                    mode=run.request.mode,
                )
            )


def _merged(selections: Sequence[GraphLabelSelection]) -> GraphLabelSelection:
    """Return one selection that names everything the given ones name."""
    return GraphLabelSelection(
        version_ids=tuple(item for each in selections for item in each.version_ids),
        build_ids=tuple(item for each in selections for item in each.build_ids),
        source_scope_ids=tuple(item for each in selections for item in each.source_scope_ids),
    )


def _sources_without_documents(
    request: LabelBackfillRequest, summary: LabelSummary
) -> tuple[str, ...]:
    """Return the named source IDs the summary has no labelled document for."""
    found = {entry.labels.source_id for entry in summary.sources}
    return tuple(sorted(set(request.source_ids) - found))


def _row(
    entry: SourceLabelCount, counts: _Counts, *, run: _Run, last_document_id: str | None
) -> SourceBackfillRow:
    """Build a source's row; the manifest comparison is kept only in a VERIFY pass."""
    return SourceBackfillRow(
        source_id=entry.labels.source_id,
        project_id=entry.labels.project_id,
        documents=entry.documents,
        pages=counts.pages,
        points_mislabelled=counts.points_mislabelled,
        points_updated=counts.points_updated,
        graph_mislabelled=counts.graph_mislabelled,
        graph_updated=counts.graph_updated,
        points_expected=counts.points_expected if run.verifies else None,
        points_labelled=counts.points_labelled if run.verifies else None,
        last_document_id=last_document_id,
    )


def _with_apply_counts(
    verified: LabelBackfillReport, applied: LabelBackfillReport, filled: int
) -> LabelBackfillReport:
    """Return the closing VERIFY report with the APPLY pass's updates and fills."""
    applied_rows = {row.source_id: row for row in applied.sources}
    rows = tuple(_copy_updates(row, applied_rows.get(row.source_id)) for row in verified.sources)
    return replace(
        verified,
        mode=BackfillMode.APPLY,
        sources=rows,
        documents_filled=filled,
        tenant_records_updated=applied.tenant_records_updated,
    )


def _copy_updates(row: SourceBackfillRow, applied: SourceBackfillRow | None) -> SourceBackfillRow:
    """Copy the APPLY pass's updates into a VERIFY row; a source APPLY never saw keeps 0."""
    if applied is None:
        return row
    return replace(row, points_updated=applied.points_updated, graph_updated=applied.graph_updated)
