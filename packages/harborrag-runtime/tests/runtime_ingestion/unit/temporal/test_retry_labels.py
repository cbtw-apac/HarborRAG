"""A retry re-checks each connection's labels, and stamps the entries planned without."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from temporalio.exceptions import ApplicationError

from harborrag_adapters.repositories.object_store import (
    ImmutableArtifactReader,
    ImmutableArtifactWriter,
    MemoryObjectStore,
)
from harborrag_core.chunking import ConnectorType
from harborrag_core.contracts.errors import MappingGap, SourceMappingError
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion import AdmissionSnapshot, SourceIdentity
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.testing.control_plane_fakes import (
    FakeConnectionRepository,
    FakeProjectRepository,
)
from harborrag_engine.ingestion.release.models import DocumentReleaseRequest
from harborrag_engine.ingestion.source.models import PlannedDocumentRelease
from harborrag_engine.ingestion.source.tasks import source_scan_id
from harborrag_runtime.ingestion import SourcePlanRepository
from harborrag_runtime.temporal.conversion import to_artifact_reference
from harborrag_runtime.temporal.ingestion_activities import IngestionActivities
from harborrag_runtime.temporal.schemas import RetryFailuresInput
from runtime_ingestion.connection_support import (
    CountingLabelResolver,
    connection_row,
    project_row,
)
from runtime_ingestion.recording_support import RecordingOperations

from ...fixtures.release import processing_profile

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "tenant-1"
ORIGINAL_TASK = "task-original"
RETRY_TASK = "task-retry"
DOCS = "docs"
WIKI = "wiki"


def _entry(
    document_id: str, *, connection_id: str = DOCS, labels: SourceLabels | None = None
) -> PlannedDocumentRelease:
    """Return a planned document of ``connection_id``, labelled when ``labels`` is given."""
    return PlannedDocumentRelease(
        document_id=document_id,
        request=DocumentReleaseRequest(
            tenant_id=TENANT,
            connector_name=connection_id,
            source=SourceRecord(
                id=f"{document_id}.md",
                source_type="text/markdown",
                locator=f"file:///{connection_id}/{document_id}.md",
            ),
            source_identity=SourceIdentity(
                tenant_id=TENANT,
                connector_type=ConnectorType.LOCAL,
                connection_id=connection_id,
                source_item_id=f"{document_id}.md",
                source_scope_id=connection_id,
            ),
            admission=AdmissionSnapshot(source_version="1"),
            processing=processing_profile(),
            configuration_fingerprint="local-config-v1",
            labels=labels,
        ),
    )


class RetryRun:
    """Retry activities over a stored original plan and the real label resolver.

    Args:
        resolver: Resolver of the connections' current labels, or ``None`` for a worker
            built without a connection store.
        store: Object store holding the original plan.
    """

    def __init__(self, resolver: CountingLabelResolver | None, store: MemoryObjectStore) -> None:
        self.plans = SourcePlanRepository(
            ImmutableArtifactWriter(store), ImmutableArtifactReader(store)
        )
        self.sources = RecordingOperations()
        self.context = StorageOperationContext.system(TENANT)
        runtime = SimpleNamespace(
            source_labels=resolver, source_plans=self.plans, sources=self.sources
        )
        self.activities = IngestionActivities(cast(Any, runtime))

    async def labelled(
        self, *entries: PlannedDocumentRelease
    ) -> tuple[PlannedDocumentRelease, ...]:
        """Check ``entries`` against the connections' labels, without the activity's wrapper."""
        return await self.activities._labelled(entries, tenant_id=TENANT)

    async def retry(self, *entries: PlannedDocumentRelease) -> list[PlannedDocumentRelease]:
        """Store ``entries`` as the original plan, retry all of them, return the retry plan."""
        await self.plans.put_pages_and_index(
            task_id=ORIGINAL_TASK,
            scan_id=source_scan_id(ORIGINAL_TASK),
            planned=entries,
            context=self.context,
        )
        result = await self.activities.prepare_retry_failures(
            RetryFailuresInput(
                RETRY_TASK, ORIGINAL_TASK, TENANT, tuple(entry.document_id for entry in entries)
            )
        )
        planned = await self.plans.documents(
            to_artifact_reference(result.plan_reference), context=self.context
        )
        return [item async for page in planned.pages() for item in page]


async def _resolver(*source_keys: str) -> CountingLabelResolver:
    """Return a resolver over one live connection per source key, all in project ``default``."""
    connections = FakeConnectionRepository()
    for source_key in source_keys:
        await connections.put(
            connection_row(
                "local",
                tenant_id=TENANT,
                connection_id=source_key,
                config={"source_path": f"/data/{source_key}"},
            )
        )
    project = project_row(tenant_id=TENANT)
    return CountingLabelResolver(connections, FakeProjectRepository({project.id: project}))


@pytest.mark.asyncio
async def test_retry_keeps_matching_plan_labels_with_one_lookup_per_connection() -> None:
    """Entries planned with the connection's current labels pass unchanged, one lookup each.

    Mutant killed: the lookup not shared, so two entries of one connection look it up
    twice.
    """
    resolver = await _resolver(DOCS)
    current = await resolver.resolve(tenant_id=TENANT, source_key=DOCS)
    resolver.lookups = 0
    store = MemoryObjectStore()
    async with store:
        retried = await RetryRun(resolver, store).retry(
            _entry("doc-1", labels=current), _entry("doc-2", labels=current)
        )

    assert [item.request.labels for item in retried] == [current, current]
    assert resolver.lookups == 1


@pytest.mark.asyncio
async def test_retry_of_entry_planned_with_other_labels_raises_source_mapping_invalid() -> None:
    """An entry whose labels differ from the connection's current ones fails the retry.

    Mutant killed: labelled entries copied without comparing, which would publish a
    retried document under a mapping that was changed since it was planned.
    """
    resolver = await _resolver(DOCS)
    stale = SourceLabels(TENANT, "prj_at_submission", "src_at_submission")
    store = MemoryObjectStore()
    async with store:
        run = RetryRun(resolver, store)
        with pytest.raises(ApplicationError) as raised:
            await run.retry(_entry("doc-1", labels=stale))
        retry_plan = await run.plans.find(
            task_id=RETRY_TASK, scan_id=source_scan_id(RETRY_TASK), context=run.context
        )

    assert raised.value.type == "source_mapping_invalid"
    assert raised.value.non_retryable is True
    assert retry_plan is None
    assert run.sources.calls == []


@pytest.mark.asyncio
async def test_retry_of_labelled_entry_whose_source_is_gone_raises_source_mapping_invalid() -> None:
    """A labelled entry of a deleted connection fails the retry, publishing nothing.

    Mutant killed: labelled entries skipping the lookup, so a deleted connection's
    documents are retried under their old labels.
    """
    resolver = await _resolver()
    labels = SourceLabels(TENANT, "prj_at_submission", "src_at_submission")
    store = MemoryObjectStore()
    async with store:
        run = RetryRun(resolver, store)
        with pytest.raises(ApplicationError) as raised:
            await run.retry(_entry("doc-1", labels=labels))
        retry_plan = await run.plans.find(
            task_id=RETRY_TASK, scan_id=source_scan_id(RETRY_TASK), context=run.context
        )

    assert raised.value.type == "source_mapping_invalid"
    assert retry_plan is None
    assert run.sources.calls == []


@pytest.mark.asyncio
async def test_retry_stamps_unlabelled_entries_once_per_connection() -> None:
    """In-flight entries planned before labels existed get their connection's labels.

    Mutants killed: stamping skipped, so the retried documents fail again with
    ``source_labels_invalid``; the lookup not cached, so it runs once per document.
    """
    resolver = await _resolver(DOCS, WIKI)
    docs = await resolver.resolve(tenant_id=TENANT, source_key=DOCS)
    wiki = await resolver.resolve(tenant_id=TENANT, source_key=WIKI)
    resolver.lookups = 0
    store = MemoryObjectStore()
    async with store:
        run = RetryRun(resolver, store)
        retried = await run.retry(
            _entry("doc-1"), _entry("doc-2"), _entry("page-1", connection_id=WIKI)
        )

    assert {item.document_id: item.request.labels for item in retried} == {
        "doc-1": docs,
        "doc-2": docs,
        "page-1": wiki,
    }
    assert resolver.lookups == 2
    assert [name for name, _, _ in run.sources.calls] == ["begin_retry"]


@pytest.mark.asyncio
async def test_retry_of_entries_whose_source_lost_its_mapping_raises_source_mapping_invalid() -> (
    None
):
    """An unlabelled entry whose connection is gone fails the retry before it is planned.

    Mutant killed: the mapping error caught and the entry retried unlabelled.
    """
    resolver = await _resolver()
    store = MemoryObjectStore()
    async with store:
        run = RetryRun(resolver, store)
        with pytest.raises(ApplicationError) as raised:
            await run.retry(_entry("doc-1"))
        retry_plan = await run.plans.find(
            task_id=RETRY_TASK, scan_id=source_scan_id(RETRY_TASK), context=run.context
        )

    assert raised.value.type == "source_mapping_invalid"
    assert raised.value.non_retryable is True
    assert retry_plan is None
    assert run.sources.calls == []


@pytest.mark.asyncio
async def test_retry_of_labelled_entry_on_worker_without_connection_store_is_refused() -> None:
    """A fully labelled retry on a worker with no label resolver is refused, not copied.

    Mutant killed: labelled entries copied before the resolver is required, which would
    let a worker without a connection store publish under unchecked labels.
    """
    labels = SourceLabels(TENANT, "prj_at_submission", "src_at_submission")
    store = MemoryObjectStore()
    async with store:
        run = RetryRun(None, store)
        with pytest.raises(ApplicationError, match="worker has no connection store") as raised:
            await run.retry(_entry("doc-1", labels=labels))
        retry_plan = await run.plans.find(
            task_id=RETRY_TASK, scan_id=source_scan_id(RETRY_TASK), context=run.context
        )

    assert raised.value.non_retryable is True
    assert retry_plan is None
    assert run.sources.calls == []


@pytest.mark.asyncio
async def test_retry_with_one_deleted_connection_plans_nothing_for_the_others() -> None:
    """One deleted connection refuses the whole retry, including entries of a live one.

    Mutant killed: the refusal caught per connection and the live connection's entries
    planned, which would leave a retry that silently drops the deleted connection's.
    """
    resolver = await _resolver(DOCS)
    docs = await resolver.resolve(tenant_id=TENANT, source_key=DOCS)
    store = MemoryObjectStore()
    async with store:
        run = RetryRun(resolver, store)
        with pytest.raises(ApplicationError) as raised:
            await run.retry(
                _entry("doc-1", labels=docs), _entry("page-1", connection_id=WIKI, labels=docs)
            )
        retry_plan = await run.plans.find(
            task_id=RETRY_TASK, scan_id=source_scan_id(RETRY_TASK), context=run.context
        )

    assert raised.value.type == "source_mapping_invalid"
    assert retry_plan is None
    assert run.sources.calls == []


@pytest.mark.asyncio
async def test_retry_check_names_changed_since_submission_for_other_labels() -> None:
    """Other labels on a live connection are reported as ``CHANGED_SINCE_SUBMISSION``.

    Mutant killed: the comparison raising ``SOURCE_MISSING``, which would send the
    operator to restore a connection that still exists.
    """
    resolver = await _resolver(DOCS)
    stale = SourceLabels(TENANT, "prj_at_submission", "src_at_submission")
    store = MemoryObjectStore()
    async with store:
        with pytest.raises(SourceMappingError) as raised:
            await RetryRun(resolver, store).labelled(_entry("doc-1", labels=stale))

    assert raised.value.gap is MappingGap.CHANGED_SINCE_SUBMISSION


@pytest.mark.asyncio
@pytest.mark.parametrize("labels", [None, SourceLabels(TENANT, "prj_x", "src_x")])
async def test_retry_check_names_source_missing_for_a_deleted_connection(
    labels: SourceLabels | None,
) -> None:
    """A deleted connection is reported as ``SOURCE_MISSING``, labelled or not.

    Mutant killed: the missing connection reported as ``CHANGED_SINCE_SUBMISSION``,
    which would tell the operator the mapping was edited when the connection is gone.
    """
    resolver = await _resolver()
    store = MemoryObjectStore()
    async with store:
        with pytest.raises(SourceMappingError) as raised:
            await RetryRun(resolver, store).labelled(_entry("doc-1", labels=labels))

    assert raised.value.gap is MappingGap.SOURCE_MISSING
