"""SourceLabelBackfill copies PostgreSQL's labels onto existing points and graph records."""

from __future__ import annotations

import ast
import inspect
import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from importlib.util import resolve_name
from pathlib import Path

import pytest

from harborrag_core.contracts.errors import HarborUnavailableError, StorageNotFoundError
from harborrag_core.indexing import FilterOperator, VectorFilter
from harborrag_core.ingestion.labels import LABEL_PAYLOAD_KEYS, LABEL_TENANT_KEY, SourceLabels
from harborrag_core.ingestion.states import GraphOwnershipScope
from harborrag_core.ports.labels import LabelPage
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    TENANT_A,
    CanaryDocument,
    CanarySource,
    canary_document_id,
    canary_project_id,
    canary_source_id,
    canary_version_id,
)
from harborrag_core.testing.label_fakes import (
    InMemoryDocumentLabels,
    InMemoryGraphLabels,
    InMemoryVectorPayloads,
)
from harborrag_engine.ingestion.maintenance import (
    EXCLUDED_STORES,
    BackfillMode,
    LabelBackfillRequest,
    PageProgress,
    SourceLabelBackfill,
    label_backfill,
)
from harborrag_engine.ingestion.projections.vector import EVIDENCE_INDEX

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TENANT_A
UNLABELLED_SOURCES = ("employees", "recruiting", "tech", "tenantb")
POINTS_PER_VERSION = 2
TENANT_LABEL_ONLY = {LABEL_TENANT_KEY: TENANT}
EMPLOYEES = canary_source_id("employees")
RECRUITING = canary_source_id("recruiting")
TYPO_SOURCE = "src_canary_typo"
STALE_DOCUMENT = next(
    document
    for document in CANARY_CORPUS.documents
    if document.source_key == "arch" and document.is_canary
)
FORBIDDEN_IMPORTS = (
    "harborrag_engine.ingestion.representations",
    "harborrag_core.ports.model_clients",
)


class _RecordingDocuments(InMemoryDocumentLabels):
    """Document fake that also logs the arguments of ``page`` and ``fill_missing``."""

    def __init__(self) -> None:
        super().__init__()
        self.page_calls: list[tuple[str, str | None, int]] = []
        self.fill_limits: list[int] = []

    async def page(
        self, tenant_id: str, source_id: str, *, after: str | None, limit: int
    ) -> LabelPage:
        """Log ``(source_id, after, limit)``, then read the page."""
        self.page_calls.append((source_id, after, limit))
        return await super().page(tenant_id, source_id, after=after, limit=limit)

    async def fill_missing(self, tenant_id: str, *, limit: int) -> int:
        """Log the limit, then fill."""
        self.fill_limits.append(limit)
        return await super().fill_missing(tenant_id, limit=limit)


class _RecordingVectors(InMemoryVectorPayloads):
    """Vector fake that also logs the filter of every ``count_records`` call."""

    def __init__(self) -> None:
        super().__init__()
        self.filters: list[VectorFilter] = []

    async def count_records(
        self, index_name: str, filters: VectorFilter, *, context: StorageOperationContext
    ) -> int:
        """Log the filter, then count."""
        self.filters.append(filters)
        return await super().count_records(index_name, filters, context=context)


@dataclass(slots=True)
class _World:
    """The three fakes and what every seeded record must hold.

    Attributes:
        documents: PostgreSQL side, logging its page calls.
        vectors: Evidence collections of both canary tenants.
        graph: Graphs of both canary tenants.
        points: ``(tenant_id, point_id, document_id)`` of every seeded point.
        records: ``(tenant_id, record_id)`` of every seeded graph record.
        must_label: Labels each TENANT_A must-label record ends with.
        keep: Properties each TENANT_A tenant-only or placeholder record ends with.
    """

    documents: _RecordingDocuments = field(default_factory=_RecordingDocuments)
    vectors: InMemoryVectorPayloads = field(default_factory=InMemoryVectorPayloads)
    graph: InMemoryGraphLabels = field(default_factory=InMemoryGraphLabels)
    points: list[tuple[str, str, str]] = field(default_factory=list)
    records: list[tuple[str, str]] = field(default_factory=list)
    must_label: dict[str, SourceLabels] = field(default_factory=dict)
    keep: dict[str, dict[str, str]] = field(default_factory=dict)


def _source_labels(source: CanarySource) -> SourceLabels:
    """Return the labels PostgreSQL holds for a canary source."""
    project = CANARY_CORPUS.project(source.project_key)
    return SourceLabels(
        project.tenant_id, canary_project_id(source.project_key), canary_source_id(source.key)
    )


def _seed_document(
    world: _World,
    document: CanaryDocument,
    labels: SourceLabels,
    *,
    stored: SourceLabels | None,
    stamped: Mapping[str, str],
) -> None:
    """Seed a document's versions, points, topology build and version-owned node."""
    tenant_id = labels.tenant_id
    document_id = canary_document_id(document)
    world.documents.add_document(
        tenant_id,
        document_id,
        connection_id=document.source_key,
        source_scope_id=document.source_key,
        labels=stored,
    )
    active_number = document.superseded_versions + 1
    for number in range(1, active_number + 1):
        version_id = canary_version_id(document, number)
        point_ids = [f"pt_{version_id}_{index}" for index in range(POINTS_PER_VERSION)]
        world.documents.add_version(
            tenant_id,
            version_id,
            document_id=document_id,
            active=number == active_number,
            evidence_point_ids=point_ids,
        )
        for index, point_id in enumerate(point_ids):
            world.vectors.add_point(
                tenant_id,
                EVIDENCE_INDEX,
                point_id,
                vector=(float(number), float(index)),
                payload={
                    "document_id": document_id,
                    "document_version_id": version_id,
                    **stamped,
                },
            )
            world.points.append((tenant_id, point_id, document_id))
    build_id = f"build_{document_id}"
    world.documents.add_build(tenant_id, build_id, document_id=document_id)
    world.graph.add_topology_record(
        tenant_id, f"topology_{document_id}", build_id=build_id, properties=stamped
    )
    world.graph.add_knowledge_record(
        tenant_id,
        f"node_{document_id}",
        ownership_scope=GraphOwnershipScope.DOCUMENT_VERSION,
        document_id=document_id,
        document_version_id=canary_version_id(document, active_number),
        properties=stamped,
    )
    for record_id in (f"topology_{document_id}", f"node_{document_id}"):
        world.records.append((tenant_id, record_id))
        if tenant_id == TENANT:
            world.must_label[record_id] = labels


def _seed_source(
    world: _World,
    source: CanarySource,
    *,
    unlabelled: Collection[str],
    stale: CanaryDocument | None,
) -> None:
    """Seed a source's mapping, its scope-owned node and its documents."""
    labels = _source_labels(source)
    stamped = {} if source.key in unlabelled else labels.payload()
    world.documents.add_source(source.key, labels)
    scope_record = f"scope_{source.key}"
    world.graph.add_knowledge_record(
        labels.tenant_id,
        scope_record,
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        source_scope_id=source.key,
        properties=stamped,
    )
    world.records.append((labels.tenant_id, scope_record))
    if labels.tenant_id == TENANT:
        world.must_label[scope_record] = labels
    for document in CANARY_CORPUS.documents:
        if document.source_key != source.key:
            continue
        is_stale = document == stale
        _seed_document(
            world,
            document,
            labels,
            stored=None if is_stale else labels,
            stamped={} if is_stale else stamped,
        )


def _seed_tenant_only_records(world: _World, *, unlabelled: Collection[str]) -> None:
    """Seed the TENANT_A records rule GL gives the tenant label only.

    The employees placeholder written before PR 7 has no label while employees is unlabelled. Every
    one of them ends with the tenant label alone.
    """
    seeded = {
        "tenant_node": (GraphOwnershipScope.TENANT, "", TENANT_LABEL_ONLY),
        "placeholder_other_scope": (
            GraphOwnershipScope.SOURCE_SCOPE,
            "external-scope",
            TENANT_LABEL_ONLY,
        ),
        "placeholder_own_scope_before_pr7": (
            GraphOwnershipScope.SOURCE_SCOPE,
            "employees",
            {} if "employees" in unlabelled else TENANT_LABEL_ONLY,
        ),
    }
    for record_id, (scope, source_scope_id, properties) in seeded.items():
        world.graph.add_knowledge_record(
            TENANT,
            record_id,
            ownership_scope=scope,
            placeholder=scope is not GraphOwnershipScope.TENANT,
            source_scope_id=source_scope_id or None,
            properties=properties,
        )
        world.records.append((TENANT, record_id))
        world.keep[record_id] = dict(TENANT_LABEL_ONLY)


def _world(
    *,
    unlabelled: Collection[str] = UNLABELLED_SOURCES,
    stale: CanaryDocument | None = None,
) -> _World:
    """Seed both canary tenants: ``unlabelled`` sources' points and records carry no labels.

    Args:
        unlabelled: Source keys whose points and graph records carry no labels yet.
        stale: A TENANT_A document whose PostgreSQL labels are still NULL, with unlabelled points.

    Returns:
        The seeded world.
    """
    world = _World()
    for source in CANARY_CORPUS.sources:
        _seed_source(world, source, unlabelled=unlabelled, stale=stale)
    _seed_tenant_only_records(world, unlabelled=unlabelled)
    return world


def _backfill(
    world: _World, on_page: Callable[[PageProgress], None] | None = None
) -> SourceLabelBackfill:
    return SourceLabelBackfill(
        documents=world.documents, vectors=world.vectors, graph=world.graph, on_page=on_page
    )


def _labels_of(properties: Mapping[str, object]) -> dict[str, object]:
    return {key: properties[key] for key in LABEL_PAYLOAD_KEYS if key in properties}


def _state(world: _World) -> tuple[dict[tuple[str, str], dict[str, object]], ...]:
    """Return every seeded point's payload and every seeded record's properties."""
    points = {
        (tenant_id, point_id): world.vectors.payload(tenant_id, EVIDENCE_INDEX, point_id)
        for tenant_id, point_id, _ in world.points
    }
    records: dict[tuple[str, str], dict[str, object]] = {
        (tenant_id, record_id): dict(world.graph.properties(tenant_id, record_id))
        for tenant_id, record_id in world.records
    }
    return points, records


async def _point_count(world: _World, tenant_id: str) -> int:
    context = StorageOperationContext.system(tenant_id, operation_kind="label_backfill")
    return await world.vectors.count_records(EVIDENCE_INDEX, VectorFilter(), context=context)


@pytest.mark.asyncio
async def test_dry_run_counts_per_source_and_changes_nothing() -> None:
    """A dry run reports the seeded mislabelled counts and writes nowhere.

    The placeholder that lacks the tenant label counts once, at tenant level, in no row.

    Mutants killed: DRY_RUN writing (handled like APPLY), which calls ``set_payload``,
    ``stamp`` and ``fill_missing``; tenant records attributed to a source, which counts
    them in that source's row; and their count reported as a gap of the dry run.
    """
    world = _world(stale=STALE_DOCUMENT)
    before = _state(world)

    report = await _backfill(world).run(LabelBackfillRequest(TENANT, BackfillMode.DRY_RUN))

    assert {row.source_id: row.points_mislabelled for row in report.sources} == {
        canary_source_id("arch"): 0,
        EMPLOYEES: 8,
        canary_source_id("finance"): 0,
        canary_source_id("recruiting"): 6,
        canary_source_id("tech"): 6,
    }
    assert report.tenant_records_mislabelled == 1
    assert "graph_mislabelled:tenant_records 1" not in report.gaps
    assert world.graph.calls["stamp_tenant_records"] == 0
    assert {row.source_id: row.graph_mislabelled for row in report.sources} == {
        canary_source_id("arch"): 0,
        EMPLOYEES: 7,
        canary_source_id("finance"): 0,
        canary_source_id("recruiting"): 7,
        canary_source_id("tech"): 7,
    }
    assert world.vectors.calls["set_payload"] == 0
    assert world.graph.calls["stamp"] == 0
    assert world.documents.calls["fill_missing"] == 0
    assert _state(world) == before
    assert report.unlabelled_points is None
    assert report.unlabelled_graph_records is None


@pytest.mark.asyncio
async def test_apply_labels_every_point_and_graph_record_from_postgres() -> None:
    """APPLY gives every point and must-label record its document's PostgreSQL labels.

    It first fills the NULL labels of a mapped document, gives tenant-only records and
    placeholders the tenant label alone, and never touches the other tenant. The report
    and ``on_page`` carry the counts APPLY changed.

    Mutants killed: the scope-owned graph pass dropped, which leaves every document-less
    scope node unlabelled and fails the run; the APPLY pass's updates dropped from the
    merged report; and a points or graph write reported as 0 updates.
    """
    world = _world(stale=STALE_DOCUMENT)
    progress: list[PageProgress] = []
    last_employees_document = max(
        canary_document_id(document)
        for document in CANARY_CORPUS.documents
        if document.source_key == "employees"
    )

    report = await _backfill(world, progress.append).run(
        LabelBackfillRequest(TENANT, BackfillMode.APPLY)
    )

    assert report.passed, report.gaps
    assert report.mode is BackfillMode.APPLY
    assert report.documents_filled == 1
    assert report.tenant_records_updated == 1
    assert {row.source_id: (row.points_updated, row.graph_updated) for row in report.sources} == {
        canary_source_id("arch"): (2, 2),
        EMPLOYEES: (8, 7),
        canary_source_id("finance"): (0, 0),
        canary_source_id("recruiting"): (6, 7),
        canary_source_id("tech"): (6, 7),
    }
    assert (
        PageProgress(TENANT, EMPLOYEES, last_employees_document, 8, 6, BackfillMode.APPLY)
        in progress
    )
    for tenant_id, point_id, document_id in world.points:
        payload = world.vectors.payload(tenant_id, EVIDENCE_INDEX, point_id)
        if tenant_id == TENANT:
            labels = world.documents.labels_of(TENANT, document_id)
            assert labels is not None
            assert _labels_of(payload) == labels.payload()
        else:
            assert _labels_of(payload) == {}
    for record_id, labels in world.must_label.items():
        assert world.graph.properties(TENANT, record_id) == labels.payload()
    for record_id, properties in world.keep.items():
        assert world.graph.properties(TENANT, record_id) == properties


@pytest.mark.asyncio
async def test_apply_never_changes_vectors_or_point_ids() -> None:
    """APPLY keeps every point ID and vector; only payload keys change.

    The fake holds no sparse vector, so the dense vector stands for both.

    Mutant killed: a write path that rebuilds a point with a new vector instead of
    merging its payload (applied in memory to the fake's ``set_payload``).
    """
    world = _world()
    vectors_before = {
        (tenant_id, point_id, world.vectors.vector(tenant_id, EVIDENCE_INDEX, point_id))
        for tenant_id, point_id, _ in world.points
    }
    count_before = await _point_count(world, TENANT)

    await _backfill(world).run(LabelBackfillRequest(TENANT, BackfillMode.APPLY))

    vectors_after = {
        (tenant_id, point_id, world.vectors.vector(tenant_id, EVIDENCE_INDEX, point_id))
        for tenant_id, point_id, _ in world.points
    }
    assert vectors_after == vectors_before
    assert await _point_count(world, TENANT) == count_before


def test_backfill_has_no_embedding_dependency() -> None:
    """The use case takes no embedder or vector-write port and imports none.

    Mutant killed: an embedder or representation builder added to the constructor or
    imported by the module, which would let the backfill re-embed.
    """
    parameters = set(inspect.signature(SourceLabelBackfill.__init__).parameters) - {"self"}
    tree = ast.parse(Path(label_backfill.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            relative = "." * node.level + (node.module or "")
            module = resolve_name(relative, label_backfill.__package__ or "")
            imported.add(module)
            imported.update(f"{module}.{alias.name}" for alias in node.names)

    assert parameters == {"documents", "vectors", "graph", "on_page"}
    assert not [name for name in imported if name.startswith(FORBIDDEN_IMPORTS)]


@pytest.mark.asyncio
async def test_rerun_updates_nothing_and_succeeds() -> None:
    """A second APPLY finds nothing to change, writes no payload and still passes.

    Mutant killed: ``set_payload`` called without the mislabelled count first, so every
    rerun rewrites every page.
    """
    world = _world(stale=STALE_DOCUMENT)
    backfill = _backfill(world)
    await backfill.run(LabelBackfillRequest(TENANT, BackfillMode.APPLY))
    set_payloads = world.vectors.calls["set_payload"]

    report = await backfill.run(LabelBackfillRequest(TENANT, BackfillMode.APPLY))

    assert [(row.points_updated, row.graph_updated) for row in report.sources] == [(0, 0)] * 5
    assert report.documents_filled == 0
    assert world.vectors.calls["set_payload"] == set_payloads
    assert report.passed, report.gaps


@pytest.mark.asyncio
async def test_interrupted_run_resumes_to_the_state_of_an_uninterrupted_run() -> None:
    """A run stopped by a store failure raises; a plain rerun reaches the same state.

    Mutant killed: a ``set_payload`` failure swallowed and its page skipped, so the run
    reports success with unlabelled points.
    """
    interrupted = _world(stale=STALE_DOCUMENT)
    interrupted.vectors.fail_after(2)
    request = LabelBackfillRequest(TENANT, BackfillMode.APPLY)

    with pytest.raises(HarborUnavailableError):
        await _backfill(interrupted).run(request)
    interrupted.vectors.fail_after(None)
    rerun = await _backfill(interrupted).run(request)
    fresh = _world(stale=STALE_DOCUMENT)
    await _backfill(fresh).run(request)

    assert rerun.passed, rerun.gaps
    assert _state(interrupted) == _state(fresh)


@pytest.mark.asyncio
async def test_apply_reports_apply_pages_then_verify_pages() -> None:
    """An APPLY run reports its labelling pages as APPLY, then the closing pass as VERIFY.

    Mutant killed: every page reported as one pass, so a caller cannot tell the labelling
    pass from the verify pass that repeats the same pages.
    """
    progress: list[PageProgress] = []

    await _backfill(_world(), progress.append).run(LabelBackfillRequest(TENANT, BackfillMode.APPLY))

    modes = [page.mode for page in progress]
    assert set(modes) == {BackfillMode.APPLY, BackfillMode.VERIFY}
    assert modes == sorted(modes, key=lambda mode: mode is BackfillMode.VERIFY)
    assert {page.points_updated for page in progress if page.mode is BackfillMode.VERIFY} == {0}


@pytest.mark.asyncio
async def test_tenant_records_are_labelled_and_checked_once_only_without_a_source_filter() -> None:
    """TENANT-owned and placeholder records are a tenant-level step of an unfiltered run.

    Each pass counts them once, APPLY stamps them once, and their gap is reported as
    ``graph_mislabelled:tenant_records <n>``, never as a source's gap. A run limited to
    named sources neither counts nor stamps them.

    Mutants killed: tenant records attributed to a source; the tenant step run in a
    filtered run; the tenant step run once per source; and the APPLY pass's tenant
    updates left out of the returned report.
    """
    filtered_world = _world()
    filtered = await _backfill(filtered_world).run(
        LabelBackfillRequest(TENANT, BackfillMode.APPLY, source_ids=(EMPLOYEES,))
    )
    verify_world = _world()
    verified = await _backfill(verify_world).run(LabelBackfillRequest(TENANT, BackfillMode.VERIFY))
    applied_world = _world()
    applied = await _backfill(applied_world).run(LabelBackfillRequest(TENANT, BackfillMode.APPLY))

    assert filtered.tenant_records_mislabelled is None
    assert filtered.tenant_records_updated == 0
    assert filtered_world.graph.calls["count_tenant_records_mislabelled"] == 0
    assert filtered_world.graph.calls["stamp_tenant_records"] == 0
    assert filtered_world.graph.properties(TENANT, "placeholder_own_scope_before_pr7") == {}
    assert "graph_mislabelled:tenant_records 1" in verified.gaps
    assert verify_world.graph.calls["count_tenant_records_mislabelled"] == 1
    first_source = canary_source_id("arch")
    assert not [gap for gap in verified.gaps if gap.startswith(f"graph_mislabelled:{first_source}")]
    assert applied.passed, applied.gaps
    assert (applied.tenant_records_mislabelled, applied.tenant_records_updated) == (0, 1)
    assert applied_world.graph.calls["count_tenant_records_mislabelled"] == 2
    assert applied_world.graph.calls["stamp_tenant_records"] == 1


@pytest.mark.asyncio
async def test_progress_of_each_source_adds_up_to_its_row() -> None:
    """Each source reports its scope-owned stamp, then its pages; together they make its row.

    The scope event comes first, with no cursor and no points.

    Mutant killed: the scope-owned stamp not reported, so the progress lines of a source
    add up to less than its row's ``graph_updated`` (C4 of Task 8.7).
    """
    progress: list[PageProgress] = []

    report = await _backfill(_world(stale=STALE_DOCUMENT), progress.append).run(
        LabelBackfillRequest(TENANT, BackfillMode.APPLY)
    )

    applied = [page for page in progress if page.mode is BackfillMode.APPLY]
    for row in report.sources:
        events = [page for page in applied if page.source_id == row.source_id]
        assert events[0].after is None
        assert events[0].points_updated == 0
        assert all(page.after is not None for page in events[1:])
        assert sum(page.graph_updated for page in events) == row.graph_updated, row.source_id
        assert sum(page.points_updated for page in events) == row.points_updated, row.source_id


@pytest.mark.asyncio
async def test_after_document_starts_after_the_cursor() -> None:
    """A resumed run reads its first page after the cursor ``on_page`` reported.

    Mutant killed: ``after_document`` ignored, so the first page call starts over at
    None. The final state alone cannot show it, which is why the page call log is read.
    """
    progress: list[PageProgress] = []
    world = _world()
    world.vectors.fail_after(1)
    request = LabelBackfillRequest(
        TENANT, BackfillMode.APPLY, source_ids=(EMPLOYEES,), batch_size=1
    )
    with pytest.raises(HarborUnavailableError):
        await _backfill(world, progress.append).run(request)
    cursor = progress[-1].after
    world.vectors.fail_after(None)
    world.documents.page_calls.clear()

    await _backfill(world).run(
        LabelBackfillRequest(
            TENANT, BackfillMode.APPLY, source_ids=(EMPLOYEES,), batch_size=1, after_document=cursor
        )
    )
    fresh = _world()
    await _backfill(fresh).run(request)

    assert cursor is not None
    assert world.documents.page_calls[0] == (EMPLOYEES, cursor, 1)
    assert _state(world) == _state(fresh)


@pytest.mark.parametrize("source_ids", [(), (EMPLOYEES, canary_source_id("recruiting"))])
def test_after_document_needs_exactly_one_source(source_ids: tuple[str, ...]) -> None:
    """A cursor without exactly one source is refused (decision L7).

    Mutant killed: the check removed, so a cursor of one source skips the first
    documents of every other source.

    Args:
        source_ids: Sources named next to the cursor.
    """
    with pytest.raises(ValueError, match="after_document"):
        LabelBackfillRequest(
            TENANT, BackfillMode.APPLY, source_ids=source_ids, after_document="doc_canary_x"
        )


def _orphan_point(world: _World) -> str:
    world.vectors.add_point(
        TENANT,
        EVIDENCE_INDEX,
        "pt_orphan",
        vector=(9.0, 9.0),
        payload={"document_id": "doc_canary_gone", "document_version_id": "ver_canary_gone"},
    )
    return "unlabelled_points:1"


def _unmapped_document(world: _World) -> str:
    world.documents.add_document(TENANT, "doc_canary_ghost", connection_id="ghost")
    return "unmapped:ghost"


def _count_gap(world: _World) -> str:
    labels = _source_labels(CANARY_CORPUS.source("employees"))
    document_id = "doc_canary_employees_extra"
    version_id = "ver_canary_employees_extra"
    world.documents.add_document(
        TENANT, document_id, connection_id="employees", source_scope_id="employees", labels=labels
    )
    world.documents.add_version(
        TENANT,
        version_id,
        document_id=document_id,
        active=True,
        evidence_point_ids=["pt_extra_0", "pt_extra_1", "pt_extra_lost"],
    )
    for point_id in ("pt_extra_0", "pt_extra_1"):
        world.vectors.add_point(
            TENANT,
            EVIDENCE_INDEX,
            point_id,
            vector=(1.0, 1.0),
            payload={
                "document_id": document_id,
                "document_version_id": version_id,
                **labels.payload(),
            },
        )
    return f"points:{EMPLOYEES} 8/9"


def _graph_orphan(world: _World) -> str:
    world.graph.add_topology_record(TENANT, "topology_orphan", build_id="build_gone")
    return "unlabelled_graph_records:1"


def _recruiting_labels() -> dict[str, str]:
    return _source_labels(CANARY_CORPUS.source("recruiting")).payload()


def _scope_node_of_another_source(world: _World) -> str:
    world.graph.add_knowledge_record(
        TENANT,
        "scope_employees",
        ownership_scope=GraphOwnershipScope.SOURCE_SCOPE,
        source_scope_id="employees",
        properties=_recruiting_labels(),
    )
    return f"graph_mislabelled:{EMPLOYEES} 1"


def _superseded_point_of_another_source(world: _World) -> str:
    document = next(
        item
        for item in CANARY_CORPUS.documents
        if item.source_key == "employees" and item.is_canary
    )
    document_id = canary_document_id(document)
    version_id = canary_version_id(document, 1)
    world.vectors.add_point(
        TENANT,
        EVIDENCE_INDEX,
        f"pt_{version_id}_0",
        vector=(1.0, 0.0),
        payload={
            "document_id": document_id,
            "document_version_id": version_id,
            **_recruiting_labels(),
        },
    )
    return f"points_mislabelled:{EMPLOYEES} 1"


@pytest.mark.parametrize(
    "defect",
    [
        pytest.param(_orphan_point, id="orphan_point"),
        pytest.param(_unmapped_document, id="unmapped_document"),
        pytest.param(_count_gap, id="count_gap"),
        pytest.param(_graph_orphan, id="graph_orphan"),
        pytest.param(_scope_node_of_another_source, id="graph_mislabelled"),
        pytest.param(_superseded_point_of_another_source, id="points_mislabelled"),
    ],
)
@pytest.mark.asyncio
async def test_verify_fails_on_each_gap(defect: Callable[[_World], str]) -> None:
    """VERIFY fails on any one gap and names it.

    The two mislabelled cases carry another known source's labels, so only the
    mislabelled count can catch them. The tenant-wide checks treat them as labelled, and
    the superseded point is outside the manifest count.

    Mutants killed: the collection-wide point or graph count skipped (orphan_point,
    graph_orphan), unmapped documents left out of the gaps, the labelled points not
    compared with the manifests (count_gap), and a mislabelled graph or point count
    left out of the gaps (graph_mislabelled, points_mislabelled).

    Args:
        defect: Adds one defect to a fully labelled world and returns its gap.
    """
    world = _world(unlabelled=())
    gap = defect(world)

    report = await _backfill(world).run(LabelBackfillRequest(TENANT, BackfillMode.VERIFY))

    assert report.passed is False
    assert report.gaps == (gap,)


@pytest.mark.asyncio
async def test_verify_accepts_placeholders_and_tenant_records_with_tenant_label_only() -> None:
    """Rule GL: tenant-owned records and placeholders pass with the tenant label alone.

    Mutant killed: a graph store that requires the project and source labels on
    tenant-owned records or placeholders (applied in memory to the fake's rule GL
    predicate).
    """
    world = _world(unlabelled=())

    verified = await _backfill(world).run(LabelBackfillRequest(TENANT, BackfillMode.VERIFY))
    applied = await _backfill(world).run(LabelBackfillRequest(TENANT, BackfillMode.APPLY))

    assert verified.passed, verified.gaps
    assert verified.unlabelled_graph_records == 0
    assert applied.passed, applied.gaps
    for record_id, properties in world.keep.items():
        assert world.graph.properties(TENANT, record_id) == properties


@pytest.mark.asyncio
async def test_only_an_unfiltered_verify_checks_the_whole_tenant() -> None:
    """A one-source VERIFY checks that source only; the unfiltered one checks the tenant.

    While recruiting is still unlabelled, verifying employees alone passes and leaves both tenant-wide
    counts None. The same VERIFY without a source filter runs them. Recruiting's own row
    already reports its graph records, so the tenant-wide graph count finds no other.

    Mutant killed: the tenant-wide checks run for a request limited to named sources, so
    a one-source run fails on the state of every other source.
    """
    world = _world(unlabelled=("recruiting",))

    one_source = await _backfill(world).run(
        LabelBackfillRequest(TENANT, BackfillMode.VERIFY, source_ids=(EMPLOYEES,))
    )
    whole_tenant = await _backfill(world).run(LabelBackfillRequest(TENANT, BackfillMode.VERIFY))

    assert one_source.passed, one_source.gaps
    assert [row.source_id for row in one_source.sources] == [EMPLOYEES]
    assert one_source.unlabelled_points is None
    assert one_source.unlabelled_graph_records is None
    assert whole_tenant.gaps == (
        f"points:{RECRUITING} 0/6",
        f"points_mislabelled:{RECRUITING} 6",
        f"graph_mislabelled:{RECRUITING} 7",
        "unlabelled_points:6",
    )
    assert whole_tenant.unlabelled_graph_records == 0


@pytest.mark.asyncio
async def test_unmapped_documents_are_gaps_only_without_a_source_filter() -> None:
    """Unmapped documents are tenant-wide: listed in a one-source run, gaps in a full one.

    Mutant killed: unmapped documents counted as gaps in a run limited to named sources,
    so another connection's documents fail a verify of one healthy source.
    """
    world = _world(unlabelled=())
    world.documents.add_document(TENANT, "doc_canary_ghost", connection_id="ghost")

    one_source = await _backfill(world).run(
        LabelBackfillRequest(TENANT, BackfillMode.VERIFY, source_ids=(EMPLOYEES,))
    )
    whole_tenant = await _backfill(world).run(LabelBackfillRequest(TENANT, BackfillMode.VERIFY))

    assert one_source.passed, one_source.gaps
    assert [item.connection_id for item in one_source.unmapped] == ["ghost"]
    assert whole_tenant.gaps == ("unmapped:ghost",)


@pytest.mark.asyncio
async def test_tenant_without_labelled_sources_counts_points_without_an_empty_list() -> None:
    """With no labelled source, every point is unlabelled and no empty list is sent.

    Mutant killed: the tenant-wide point count sent as ``NOT_IN []``, which a vector
    store may reject or read differently from the fake.
    """
    documents = InMemoryDocumentLabels()
    documents.add_document(TENANT, "doc_canary_ghost", connection_id="ghost")
    vectors = _RecordingVectors()
    vectors.add_point(
        TENANT,
        EVIDENCE_INDEX,
        "pt_ghost",
        vector=(1.0, 1.0),
        payload={"document_id": "doc_canary_ghost", "document_version_id": "ver_canary_ghost"},
    )
    backfill = SourceLabelBackfill(
        documents=documents, vectors=vectors, graph=InMemoryGraphLabels()
    )

    report = await backfill.run(LabelBackfillRequest(TENANT, BackfillMode.VERIFY))

    assert report.gaps == ("unmapped:ghost", "unlabelled_points:1")
    assert vectors.filters
    assert not [
        condition
        for sent in vectors.filters
        for condition in (*sent.must, *sent.should, *sent.must_not)
        if condition.operator in {FilterOperator.IN, FilterOperator.NOT_IN} and not condition.value
    ]


def test_plain_string_mode_is_coerced_and_unknown_mode_is_refused() -> None:
    """A mode given as its string value becomes the enum; an unknown one is refused.

    Mutant killed: the mode kept as a plain string, so ``"verify"`` reaches the run
    with every identity check false and passes with nothing verified.
    """
    request = LabelBackfillRequest(TENANT, "verify")  # type: ignore[arg-type]  # untyped caller

    assert request.mode is BackfillMode.VERIFY
    with pytest.raises(ValueError, match="verfy"):
        LabelBackfillRequest(TENANT, "verfy")  # type: ignore[arg-type]  # untyped caller


@pytest.mark.parametrize("source_ids", [(TYPO_SOURCE,), (EMPLOYEES, TYPO_SOURCE)])
@pytest.mark.parametrize("mode", list(BackfillMode))
@pytest.mark.asyncio
async def test_named_source_without_documents_is_a_gap(
    mode: BackfillMode, source_ids: tuple[str, ...]
) -> None:
    """A named source with no labelled document fails the run instead of passing empty.

    A mistyped source ID and a source with no documents both lack a summary row, so a run
    over them never passes with nothing checked.

    Mutant killed: named sources missing from the summary ignored, so verifying a
    mistyped source passes with no row and no gap.

    Args:
        mode: Backfill mode under test.
        source_ids: Named sources, one of them unknown to PostgreSQL.
    """
    world = _world(unlabelled=())

    report = await _backfill(world).run(LabelBackfillRequest(TENANT, mode, source_ids=source_ids))

    assert report.passed is False
    assert report.gaps == (f"no_documents:{TYPO_SOURCE}",)


@pytest.mark.asyncio
async def test_pages_respect_batch_size() -> None:
    """Every page and every fill asks for at most ``batch_size`` documents.

    Mutant killed: ``batch_size`` ignored, so one page reads a whole large source.
    """
    world = _world(stale=STALE_DOCUMENT)

    report = await _backfill(world).run(
        LabelBackfillRequest(TENANT, BackfillMode.APPLY, batch_size=2)
    )

    assert {limit for _, _, limit in world.documents.page_calls} == {2}
    assert set(world.documents.fill_limits) == {2}
    assert {row.source_id: row.pages for row in report.sources} == {
        canary_source_id("arch"): 2,
        EMPLOYEES: 2,
        canary_source_id("finance"): 2,
        canary_source_id("recruiting"): 2,
        canary_source_id("tech"): 2,
    }
    assert report.passed, report.gaps


@pytest.mark.asyncio
async def test_report_lists_excluded_stores() -> None:
    """The report names the stores the backfill does not label."""
    report = await _backfill(_world()).run(LabelBackfillRequest(TENANT, BackfillMode.DRY_RUN))

    assert report.excluded_stores == EXCLUDED_STORES
    assert EXCLUDED_STORES == (
        "derived_vectors",
        "entity_summaries",
        "conversation_memory",
        "harbor_entities",
    )


@pytest.mark.parametrize("mode", list(BackfillMode))
@pytest.mark.asyncio
async def test_missing_evidence_collection_raises_in_every_mode(mode: BackfillMode) -> None:
    """A tenant with documents but no evidence collection fails, DRY_RUN included.

    Mutant killed: the not-found error caught and counted as zero mislabelled points,
    which reports a tenant with no collection as clean (ERR-2).

    Args:
        mode: Backfill mode under test.
    """
    world = _world()
    world.vectors = InMemoryVectorPayloads()

    with pytest.raises(StorageNotFoundError):
        await _backfill(world).run(LabelBackfillRequest(TENANT, mode))

    assert world.vectors.calls["set_payload"] == 0


@pytest.mark.asyncio
async def test_page_log_carries_counts_and_never_the_cursor(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each page logs its tenant, source and counts, and never a document ID.

    Mutant killed: the resume cursor added to the page log; it goes to ``on_page`` only.

    Args:
        caplog: Captures the use case's log records.
    """
    world = _world()
    document_ids = [
        canary_document_id(document)
        for document in CANARY_CORPUS.documents
        if document.source_key == "employees"
    ]
    caplog.set_level(logging.INFO, logger=label_backfill.logger.name)

    await _backfill(world).run(
        LabelBackfillRequest(TENANT, BackfillMode.APPLY, source_ids=(EMPLOYEES,), batch_size=1)
    )

    pages = [record for record in caplog.records if record.msg == "labels.backfill_page"]
    assert pages
    for record in pages:
        assert record.__dict__["tenant_id"] == TENANT
        assert record.__dict__["source_id"] == EMPLOYEES
        assert record.__dict__["documents_count"] == 1
        assert {"points_updated", "graph_updated"} <= set(record.__dict__)
        assert not [item for item in document_ids if item in repr(record.__dict__)]
