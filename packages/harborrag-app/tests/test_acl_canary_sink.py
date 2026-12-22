"""``OperationsSourceSink`` writes the canary corpus through the local operations."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
from collections.abc import Callable, Coroutine
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from canary_stack import (
    DOCUMENTS,
    EMPLOYEES,
    PROJECT,
    SOURCE_FOLDER,
    TENANT,
    WORKER_ROOT,
    Stack,
    deny_creation,
    sink_source,
)

from harborrag_app.cli.acl_canary_sink import CANARY_FOLDER, OperationsSourceSink, SinkPolling
from harborrag_app.operations import ConnectionRef, Scope
from harborrag_app.operations.schemas.connections import (
    ConnectionWriteRequest,
    IngestionStartRequest,
)
from harborrag_core.contracts.errors import (
    CanaryRefusal,
    CanaryResetRefusedError,
    HarborAlreadyRunningError,
    HarborConflictError,
    HarborDeadlineExceeded,
    HarborInUseError,
    HarborNoIndexedContentError,
    HarborNotFoundError,
    HarborPreconditionFailedError,
    HarborUnavailableError,
    UnknownReferenceError,
)
from harborrag_core.ports.canary import SinkSource
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.canary_corpus import TENANT_A, CanaryDocument, CanaryProject

pytestmark = [pytest.mark.unit, pytest.mark.acl]

_OLD_NOTE = CanaryDocument("employees", "old-note.md", "Retired note of source employees.")
_WORKER_PATH = f"/data/sources/{SOURCE_FOLDER}"
_CONFIG = {"source_path": _WORKER_PATH, "fail_on_error": True, "checksum_mode": "sha256"}


def _assert_names_only(message: str, *names: str) -> None:
    """The message names each of ``names`` and no document name or text."""
    for name in names:
        assert name in message
    for document in (*DOCUMENTS, _OLD_NOTE):
        assert document.text not in message
        assert document.name not in message


def _modes(*paths: Path) -> list[int]:
    return [stat.S_IMODE(path.stat().st_mode) for path in paths]


@pytest.fixture
def host_root(tmp_path: Path) -> Path:
    """An empty folder that stands for the one the stack mounts into its workers."""
    root = tmp_path / "docs"
    root.mkdir()
    return root


@pytest.fixture
def stack(host_root: Path) -> Stack:
    """A stack holding nothing yet."""
    return Stack(host_root)


@pytest.fixture
def sleeps() -> list[float]:
    """Each pause the sink made, in seconds."""
    return []


@pytest.fixture
def sink(stack: Stack, host_root: Path, sleeps: list[float]) -> OperationsSourceSink:
    """A sink over ``stack`` whose pauses are recorded and return at once."""

    async def pause(seconds: float) -> None:
        sleeps.append(seconds)
        await asyncio.sleep(0)

    polling = SinkPolling(sleep=pause)
    return OperationsSourceSink(
        stack, host_root=host_root, worker_root=WORKER_ROOT, polling=polling
    )


def _short_sink(
    stack: Stack,
    host_root: Path,
    sleep: Callable[[float], Coroutine[Any, Any, None]] | None = None,
) -> OperationsSourceSink:
    """A sink that gives up a tenth of a second after it starts waiting.

    Its pauses last as long as asked, or as ``sleep`` makes them.
    """
    polling = SinkPolling(wait=timedelta(seconds=0.1), sleep=sleep or asyncio.sleep)
    return OperationsSourceSink(
        stack, host_root=host_root, worker_root=WORKER_ROOT, polling=polling
    )


async def _no_pause(seconds: float) -> None:
    """Return at once, so only a read that never answers uses up the wait."""
    await asyncio.sleep(0)


async def _ready_source(sink: OperationsSourceSink) -> SinkSource:
    await sink.ensure_project(PROJECT)
    return await sink.ensure_source(EMPLOYEES, tenant_id=TENANT)


async def _bounded[T](call: Coroutine[Any, Any, T]) -> T:
    """Await ``call``, failing the test rather than hanging if the sink never gives up."""
    return await asyncio.wait_for(call, timeout=5)


_GUARDED: dict[str, Callable[[OperationsSourceSink, TenantId], Coroutine[Any, Any, object]]] = {
    "sources": lambda sink, tenant: sink.sources(tenant),
    "ensure_project": lambda sink, tenant: sink.ensure_project(
        CanaryProject(PROJECT.key, PROJECT.display_name, tenant)
    ),
    "ensure_source": lambda sink, tenant: sink.ensure_source(EMPLOYEES, tenant_id=tenant),
    "remove_source": lambda sink, tenant: sink.remove_source(sink_source(), tenant_id=tenant),
    "ingest": lambda sink, tenant: sink.ingest(sink_source(), DOCUMENTS, tenant_id=tenant),
}


@pytest.mark.parametrize("tenant", ["DEFAULT", "CANARY-NOPE"])
@pytest.mark.parametrize("method", sorted(_GUARDED))
@pytest.mark.asyncio
async def test_operations_sink_refuses_every_call_for_a_tenant_outside_the_corpus(
    sink: OperationsSourceSink, stack: Stack, host_root: Path, method: str, tenant: str
) -> None:
    """Every method refuses a tenant outside the corpus before any call or file write.

    Mutant killed: one method skips the tenant guard, so it can purge a real tenant's source.
    """
    with pytest.raises(CanaryResetRefusedError) as refused:
        await _GUARDED[method](sink, TenantId(tenant))

    assert refused.value.reason is CanaryRefusal.NOT_A_TEST_TENANT
    assert stack.calls == []
    assert list(host_root.iterdir()) == []


@pytest.mark.asyncio
async def test_sink_writes_the_corpus_documents_under_the_hidden_canary_folder(
    sink: OperationsSourceSink, host_root: Path
) -> None:
    """Each document is a file of its text in its tenant's and source's hidden folder.

    Mutant killed: the files go straight under the mounted folder, which the docs site
    publishes and the default connection reads.
    """
    source = await _ready_source(sink)

    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    folder = host_root / SOURCE_FOLDER
    written = {path.name: path.read_text(encoding="utf-8") for path in folder.iterdir()}
    assert written == {document.name: document.text for document in DOCUMENTS}
    assert [path.name for path in host_root.iterdir()] == [CANARY_FOLDER]


@pytest.mark.asyncio
async def test_sink_writes_folders_and_files_the_worker_user_can_read(
    sink: OperationsSourceSink, host_root: Path
) -> None:
    """Folders are 0755 and files 0644 whatever the umask, unchanged files included.

    Mutant killed: folders and files keep the modes the umask gives them, so the workers'
    own user cannot list or read them.
    """
    source = await _ready_source(sink)
    folder = host_root / SOURCE_FOLDER
    previous = os.umask(0o077)
    try:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)
        (folder / DOCUMENTS[0].name).chmod(0o600)
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)
    finally:
        os.umask(previous)

    assert _modes(host_root / CANARY_FOLDER, folder.parent, folder) == [0o755] * 3
    assert _modes(*folder.iterdir()) == [0o644] * len(DOCUMENTS)


@pytest.mark.asyncio
async def test_sink_points_the_connection_at_the_worker_path_and_returns_its_source_id(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """The source is a create-only local-file connection on its folder's worker path.

    Mutant killed: the connection reads the host path, or leaves ``fail_on_error`` off so a
    folder the workers cannot list counts as an empty source.
    """
    await sink.ensure_project(PROJECT)

    source = await sink.ensure_source(EMPLOYEES, tenant_id=TENANT)

    [put] = [call for call in stack.calls if call.operation_id == "put_connection"]
    scope, ref, body = put.args
    assert isinstance(scope, Scope) and isinstance(body, ConnectionWriteRequest)
    assert (scope.tenant_id, ref) == (TENANT_A, ConnectionRef(PROJECT.key, "employees"))
    assert body.source_type == "local_file"
    assert body.config == {
        "source_path": f"/data/sources/{SOURCE_FOLDER}",
        "fail_on_error": True,
        "checksum_mode": "sha256",
    }
    assert put.kwargs == {"if_match": None, "if_none_match": "*", "origin": "operator"}
    assert source == SinkSource("employees", ProjectId(PROJECT.key), SourceId("src_employees"))


@pytest.mark.asyncio
async def test_sink_ensures_a_project_once(sink: OperationsSourceSink, stack: Stack) -> None:
    """A second ``ensure_project`` reads the project and creates nothing."""
    first = await sink.ensure_project(PROJECT)
    second = await sink.ensure_project(PROJECT)

    assert first == second == ProjectId(PROJECT.key)
    assert stack.operation_ids() == ["get_project", "put_project", "get_project"]
    put = stack.calls[1]
    assert put.kwargs == {"if_match": None, "if_none_match": "*"}


@pytest.mark.asyncio
async def test_sink_ensures_a_source_once(sink: OperationsSourceSink, stack: Stack) -> None:
    """A second ``ensure_source`` reads the connection and writes nothing."""
    first = await _ready_source(sink)
    second = await sink.ensure_source(EMPLOYEES, tenant_id=TENANT)

    assert first == second
    assert stack.operation_ids().count("put_connection") == 1


@pytest.mark.asyncio
async def test_sink_refuses_a_source_before_its_project(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A source of a missing project is an unknown reference to ``project_id``."""
    with pytest.raises(UnknownReferenceError) as refused:
        await sink.ensure_source(EMPLOYEES, tenant_id=TENANT)

    assert refused.value.details == {"field": "project_id"}
    assert isinstance(refused.value.__cause__, HarborNotFoundError)


@pytest.mark.asyncio
async def test_sink_lists_every_connection_across_pages(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """``sources`` follows every page and keeps a connection that is being removed.

    Mutant killed: only the first page is read, which hides a foreign source from the
    reset's guard.
    """
    stack.page_size = 2
    for key in ("arch", "employees", "extra"):
        stack.add_connection(TENANT_A, PROJECT.key, key)
    stack.held[(TENANT_A, PROJECT.key, "extra")].removal_polls = 5
    stack.add_connection("CANARY-TENANT-B", "canary-project-b", "tenantb")

    sources = await sink.sources(TENANT)

    assert sources == tuple(sink_source(key) for key in ("arch", "employees", "extra"))
    listed = [call for call in stack.calls if call.operation_id == "list_connections"]
    assert [call.kwargs["cursor"] for call in listed] == [None, "2"]
    assert all(call.kwargs["status"] is None for call in listed)


@pytest.mark.asyncio
async def test_sink_ingests_with_full_scans_and_waits_for_the_run_to_end(
    sink: OperationsSourceSink, stack: Stack, sleeps: list[float]
) -> None:
    """Each run reads the whole folder, and ``ingest`` returns once it has ended."""
    source = await _ready_source(sink)
    stack.run_polls = 3

    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    [start] = [call for call in stack.calls if call.operation_id == "start_ingestion"]
    request = start.args[1]
    assert isinstance(request, IngestionStartRequest)
    assert (request.mode, request.updated_after, request.item_refs) == ("incremental", None, [])
    assert stack.operation_ids().count("get_ingestion") == 4
    assert len(sleeps) == 4


@pytest.mark.asyncio
async def test_sink_leaves_unchanged_files_untouched(
    sink: OperationsSourceSink, host_root: Path
) -> None:
    """Ingesting the same documents again rewrites no file, so no new version is made.

    Mutant killed: every file is rewritten on each reset.
    """
    source = await _ready_source(sink)
    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)
    folder = host_root / SOURCE_FOLDER
    for path in folder.iterdir():
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))

    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    assert {path.stat().st_mtime_ns for path in folder.iterdir()} == {1_000_000_000}


@pytest.mark.asyncio
async def test_sink_runs_again_until_the_deleted_file_is_retired(
    sink: OperationsSourceSink, stack: Stack, host_root: Path
) -> None:
    """A document no longer named loses its file and is retired by a second scan.

    Mutants killed: one run only, which leaves the retired document active, and files the
    corpus no longer names kept.
    """
    source = await _ready_source(sink)
    await sink.ingest(source, (*DOCUMENTS, _OLD_NOTE), tenant_id=TENANT)
    starts = stack.operation_ids().count("start_ingestion")

    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    assert stack.operation_ids().count("start_ingestion") - starts == 2
    assert not (host_root / SOURCE_FOLDER / _OLD_NOTE.name).exists()
    assert set(stack.held[(TENANT_A, PROJECT.key, "employees")].active) == {
        d.name for d in DOCUMENTS
    }


@pytest.mark.asyncio
async def test_sink_raises_when_the_source_still_holds_another_document(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """Two runs that leave another document active raise naming the source key.

    Mutant killed: a source holding more documents than given counts as done.
    """
    source = await _ready_source(sink)
    await sink.ingest(source, (*DOCUMENTS, _OLD_NOTE), tenant_id=TENANT)
    stack.missing_threshold = 3

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees")
    assert stack.operation_ids().count("start_ingestion") == 3


@pytest.mark.asyncio
async def test_sink_raises_when_the_source_holds_fewer_documents_than_files(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A file the workers read but keep no document for leaves the source short.

    Mutant killed: a short count waits for a second run instead of raising at once.
    """
    source = await _ready_source(sink)
    stack.dropped = {DOCUMENTS[2].name}

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    message = str(raised.value)
    _assert_names_only(message, "employees", "holds 2 documents after ingestion ing_1, not 3")
    assert stack.operation_ids().count("start_ingestion") == 1


@pytest.mark.asyncio
async def test_sink_raises_when_a_run_does_not_find_every_file(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A run that finds fewer files than written raises naming the run and the counts.

    Mutant killed: the run's own file count unchecked, which leaves the short count.
    """
    source = await _ready_source(sink)
    stack.unreadable = {DOCUMENTS[2].name}

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "ingestion ing_1 found 2 files", "not 3")
    assert stack.operation_ids().count("start_ingestion") == 1


@pytest.mark.parametrize(
    ("status", "failed"),
    [pytest.param("failed", 0, id="failed"), pytest.param("cancelled", 0, id="cancelled")],
)
@pytest.mark.asyncio
async def test_sink_raises_naming_the_connection_when_the_run_fails(
    sink: OperationsSourceSink, stack: Stack, status: str, failed: int
) -> None:
    """A run that does not succeed raises naming the source key and the run."""
    source = await _ready_source(sink)
    stack.run_status, stack.run_failed = status, failed

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "ing_1", status)


@pytest.mark.asyncio
async def test_sink_raises_naming_the_connection_when_the_run_is_partial(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A run that reads ``succeeded`` with a failed item raises.

    Mutant killed: a partial run, which the API reports as ``succeeded``, counts as done.
    """
    source = await _ready_source(sink)
    stack.run_failed = 1

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "ing_1", "parse_error")


@pytest.mark.asyncio
async def test_sink_raises_when_the_source_has_no_searchable_document(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """Counted documents that no search narrowed to the source finds raise.

    Mutant killed: the run and the count stand as proof, although the vector store lost
    the source's points.
    """
    source = await _ready_source(sink)
    stack.searchable = False

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees")
    searches = [call.args[1] for call in stack.calls if call.operation_id == "search"]
    assert [request.query for request in searches] == [d.text for d in DOCUMENTS]
    assert {(tuple(r.source_ids or ()), r.lane) for r in searches} == {
        (("src_employees",), "sparse")
    }


@pytest.mark.asyncio
async def test_sink_names_the_source_when_the_tenant_has_nothing_indexed(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A tenant with nothing indexed raises naming the source key, from the cause."""
    source = await _ready_source(sink)
    cause = HarborNoIndexedContentError("nothing has been ingested yet")
    stack.errors["search"] = cause

    with pytest.raises(HarborNoIndexedContentError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees")
    assert raised.value.__cause__ is cause


@pytest.mark.asyncio
async def test_sink_names_the_source_when_an_ingestion_is_already_running(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A run already active keeps its details and gains the source key."""
    source = await _ready_source(sink)
    cause = HarborAlreadyRunningError("busy", details={"ingestion_id": "ing_9"})
    stack.errors["start_ingestion"] = cause

    with pytest.raises(HarborAlreadyRunningError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees")
    assert raised.value.details == {"ingestion_id": "ing_9"}
    assert raised.value.__cause__ is cause


@pytest.mark.asyncio
async def test_sink_gives_up_after_its_deadline(stack: Stack, host_root: Path) -> None:
    """A run that never ends raises at the deadline, naming it and how to cancel it.

    Mutant killed: no deadline, so a stuck run hangs the reset.
    """
    sink = _short_sink(stack, host_root)
    source = await _ready_source(sink)
    stack.run_polls = None

    with pytest.raises(HarborDeadlineExceeded) as raised:
        await _bounded(sink.ingest(source, DOCUMENTS, tenant_id=TENANT))

    message = str(raised.value)
    _assert_names_only(
        message, "employees", f"harborrag ingestions cancel ing_1 --tenant {TENANT_A}"
    )


@pytest.mark.asyncio
async def test_sink_removal_purges_the_connection_and_its_files(
    sink: OperationsSourceSink, stack: Stack, host_root: Path
) -> None:
    """One purge, a wait until the connection is gone, then its folder is deleted."""
    source = await _ready_source(sink)
    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)
    stack.removal_polls = 2
    del stack.calls[:]

    await sink.remove_source(source, tenant_id=TENANT)

    assert stack.operation_ids() == ["delete_connection"] + ["get_connection"] * 3
    assert stack.calls[0].kwargs == {"purge": True}
    assert (TENANT_A, PROJECT.key, "employees") not in stack.held
    assert not (host_root / SOURCE_FOLDER).exists()
    assert (host_root / CANARY_FOLDER / TENANT_A).is_dir()


@pytest.mark.asyncio
async def test_sink_removal_gives_up_naming_the_job_when_the_row_stays_deleting(
    stack: Stack, host_root: Path
) -> None:
    """A never-ending removal raises at the deadline naming its job, after one delete.

    The API retries it, and a reset refuses the connection until then, so the message says
    what to wait for. The files are gone by then, since the connection takes no more runs
    and no later reset removes them. Mutant killed: no deadline on the removal, a delete
    sent again on every read, the message promising that another reset retries it, or the
    folder deleted only after the wait, which leaves it behind for good.
    """
    sink = _short_sink(stack, host_root)
    source = await _ready_source(sink)
    stack.run_polls = 0
    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)
    stack.removal_polls = None

    with pytest.raises(HarborDeadlineExceeded) as raised:
        await _bounded(sink.remove_source(source, tenant_id=TENANT))

    gone = f"`harborrag connections get {PROJECT.key}/employees --tenant {TENANT_A}` finds nothing"
    _assert_names_only(str(raised.value), "employees", "job_7", f"wait until {gone}")
    assert stack.operation_ids().count("delete_connection") == 1
    assert not (host_root / SOURCE_FOLDER).exists()


@pytest.mark.asyncio
async def test_sink_removal_refused_while_a_grant_names_the_source_keeps_its_files(
    sink: OperationsSourceSink, stack: Stack, host_root: Path
) -> None:
    """A purge refused over a grant on the source passes through and deletes nothing.

    Mutant killed: the source's files go before the purge is accepted, so a refused purge
    leaves a connection whose next run retires every document.
    """
    source = await _ready_source(sink)
    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)
    refusal = HarborInUseError("a grant names it", details={"grant_ids": ["gnt_1"]})
    stack.errors["delete_connection"] = refusal
    del stack.calls[:]

    with pytest.raises(HarborInUseError) as raised:
        await sink.remove_source(source, tenant_id=TENANT)

    assert raised.value is refusal
    assert raised.value.details == {"grant_ids": ["gnt_1"]}
    assert stack.operation_ids() == ["delete_connection"]
    assert sorted(path.name for path in (host_root / SOURCE_FOLDER).iterdir()) == sorted(
        document.name for document in DOCUMENTS
    )


@pytest.mark.parametrize(
    ("source", "documents"),
    [
        pytest.param(sink_source("../escape"), DOCUMENTS, id="source-key"),
        pytest.param(sink_source(), (CanaryDocument("employees", "../escape.md", "x"),), id="name"),
    ],
)
@pytest.mark.asyncio
async def test_sink_refuses_a_path_that_would_leave_its_source_folder(
    sink: OperationsSourceSink,
    stack: Stack,
    host_root: Path,
    source: SinkSource,
    documents: tuple[CanaryDocument, ...],
) -> None:
    """A source key or document name holding a path is refused before any write.

    Mutant killed: a source key or document name with a path in it writes outside the folder.
    """
    with pytest.raises(ValueError, match="plain file name"):
        await sink.ingest(source, documents, tenant_id=TENANT)

    assert stack.calls == []
    assert list(host_root.iterdir()) == []


@pytest.mark.asyncio
async def test_sink_raises_when_the_workers_see_an_empty_folder_while_the_count_holds(
    sink: OperationsSourceSink, stack: Stack, tmp_path: Path
) -> None:
    """A run that finds no file fails, though the retired documents still count.

    The source keeps its documents for two scans after the workers stop seeing them.
    Mutant killed: the run's own file count unchecked, so a stale count passes.
    """
    source = await _ready_source(sink)
    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)
    stack.host_root = tmp_path / "unmounted"

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "ingestion ing_2 found 0 files", "not 3")


@pytest.mark.asyncio
async def test_sink_raises_when_the_runs_index_fewer_files_than_it_changed(
    sink: OperationsSourceSink, stack: Stack, host_root: Path, tmp_path: Path
) -> None:
    """Workers reading an older copy of the folder find every changed file unchanged.

    Mutant killed: the files the runs indexed unchecked, so the old text stands.
    """
    source = await _ready_source(sink)
    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)
    stale = tmp_path / "stale"
    shutil.copytree(host_root, stale)
    stack.host_root = stale
    changed = tuple(replace(document, text=f"{document.text} Revised.") for document in DOCUMENTS)

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, changed, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "indexed 0 of the 3 files")


@pytest.mark.parametrize(
    "revised",
    [
        pytest.param("Revised note.", id="other-text"),
        pytest.param(DOCUMENTS[1].text.rsplit(" ", 1)[0], id="part-of-the-old-text"),
    ],
)
@pytest.mark.asyncio
async def test_sink_raises_when_the_index_keeps_a_document_s_old_text(
    sink: OperationsSourceSink, stack: Stack, revised: str
) -> None:
    """A document whose new text never reached the index fails its own search.

    Its old text still shares words with every query, so a count of the documents the
    searches return passes. Mutants killed: the union of every search's documents counted,
    and a passage that only contains the new text accepted.
    """
    source = await _ready_source(sink)
    await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)
    stack.stale_index = {DOCUMENTS[1].name}
    changed = (DOCUMENTS[0], replace(DOCUMENTS[1], text=revised), DOCUMENTS[2])

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, changed, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "current text of 2 of its 3 documents")


@pytest.mark.asyncio
async def test_sink_raises_when_one_document_is_not_searchable(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """Searches that find some documents but not all raise with both counts.

    Mutant killed: any searchable document counts as proof for the source.
    """
    source = await _ready_source(sink)
    stack.unsearchable = {DOCUMENTS[2].name}

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "current text of 2 of its 3 documents")


@pytest.mark.asyncio
async def test_sink_refuses_a_held_connection_being_removed(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A connection being removed is refused naming the source and how to wait for it.

    Mutant killed: the connection reused, so its run fails after the keys are revoked.
    """
    await sink.ensure_project(PROJECT)
    stack.add_connection(TENANT_A, PROJECT.key, "employees", config=_CONFIG).status = "deleting"

    with pytest.raises(HarborConflictError) as raised:
        await sink.ensure_source(EMPLOYEES, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "being removed", "harborrag connections get")
    assert "put_connection" not in stack.operation_ids()


@pytest.mark.asyncio
async def test_sink_refuses_a_held_connection_of_another_source_type(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A connection of another type is refused naming the source and how to delete it.

    Mutant killed: any source type reused, so the reset ingests from another system.
    """
    await sink.ensure_project(PROJECT)
    stack.add_connection(
        TENANT_A, PROJECT.key, "employees", source_type="confluence", config=_CONFIG
    )

    with pytest.raises(HarborConflictError) as raised:
        await sink.ensure_source(EMPLOYEES, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "confluence", "harborrag connections delete")
    assert "put_connection" not in stack.operation_ids()


@pytest.mark.parametrize(
    ("status", "source_type"),
    [("deleting", "local_file"), ("active", "confluence")],
    ids=["being-removed", "another-type"],
)
@pytest.mark.asyncio
async def test_sink_check_of_held_sources_refuses_an_unusable_one_in_any_tenant(
    sink: OperationsSourceSink, stack: Stack, status: str, source_type: str
) -> None:
    """Every corpus tenant's connections are read, and an unusable one is refused.

    Only reads are made. Mutant killed: the held connections read but not checked.
    """
    held = stack.add_connection(
        "CANARY-TENANT-B", "canary-project-b", "tenantb", source_type=source_type
    )
    held.status = status

    with pytest.raises(HarborConflictError) as raised:
        await sink.check_held_sources()

    _assert_names_only(str(raised.value), "tenantb", "reset again")
    assert set(stack.operation_ids()) == {"get_connection", "list_connections"}


@pytest.mark.asyncio
async def test_sink_check_of_held_sources_puts_back_a_later_tenant_s_drifted_connection(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A later tenant's connection with other settings is put back before the reset.

    Mutant killed: the check only refuses, which leaves the repair until after the first
    tenant's keys are revoked.
    """
    stack.projects.add(("CANARY-TENANT-B", "canary-project-b"))
    held = stack.add_connection(
        "CANARY-TENANT-B", "canary-project-b", "tenantb", config={"fail_on_error": False}
    )
    etag = held.etag

    await sink.check_held_sources()

    [put] = [call for call in stack.calls if call.operation_id == "put_connection"]
    assert put.args[2].config == {
        "source_path": f"/data/sources/{CANARY_FOLDER}/CANARY-TENANT-B/tenantb",
        "fail_on_error": True,
        "checksum_mode": "sha256",
    }
    assert put.kwargs["if_match"] == etag


@pytest.mark.parametrize(
    ("setting", "held_value"),
    [
        ("source_path", "/data/sources/elsewhere"),
        ("fail_on_error", False),
        ("checksum_mode", "mtime"),
    ],
)
@pytest.mark.asyncio
async def test_sink_puts_back_a_held_connection_whose_settings_differ(
    sink: OperationsSourceSink, stack: Stack, setting: str, held_value: object
) -> None:
    """A held connection with another setting is put back, if it is still as read.

    Mutants killed: the held settings trusted, so the workers read another folder or skip
    unreadable files; and the repair sent without the version read.
    """
    await sink.ensure_project(PROJECT)
    held = stack.add_connection(
        TENANT_A, PROJECT.key, "employees", config={**_CONFIG, setting: held_value}
    )
    etag = held.etag

    source = await sink.ensure_source(EMPLOYEES, tenant_id=TENANT)

    [put] = [call for call in stack.calls if call.operation_id == "put_connection"]
    assert put.args[2].config == _CONFIG
    assert put.kwargs == {"if_match": etag, "if_none_match": None, "origin": "operator"}
    assert source == SinkSource("employees", ProjectId(PROJECT.key), SourceId("src_employees"))


@pytest.mark.asyncio
async def test_sink_refuses_a_repair_when_the_connection_changed_meanwhile(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A repair that loses the race to another writer is refused naming the source.

    Mutant killed: the refused repair ignored, so the reset uses the other writer's
    settings.
    """
    await sink.ensure_project(PROJECT)
    stack.add_connection(
        TENANT_A, PROJECT.key, "employees", config={**_CONFIG, "fail_on_error": False}
    )
    stack.errors["put_connection"] = HarborPreconditionFailedError("the connection changed")

    with pytest.raises(HarborPreconditionFailedError) as raised:
        await sink.ensure_source(EMPLOYEES, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "reset again")


@pytest.mark.parametrize("problem", ["cannot create", "foreign entry"])
@pytest.mark.asyncio
async def test_sink_refuses_a_source_folder_it_cannot_write(
    sink: OperationsSourceSink,
    stack: Stack,
    host_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    """A source folder this user cannot write is refused before any connection call.

    The reset calls ``ensure_source`` before it revokes any key. The error names the
    source and the folder, never a file. Mutants killed: the folder's write check
    removed, and a file another user owns accepted.
    """
    await sink.ensure_project(PROJECT)
    folder = host_root / SOURCE_FOLDER
    if problem == "cannot create":
        deny_creation(monkeypatch, folder)
    else:
        folder.mkdir(parents=True)
        (folder / DOCUMENTS[0].name).write_text("left by another user", encoding="utf-8")
        monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    del stack.calls[:]

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ensure_source(EMPLOYEES, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", str(folder), "PermissionError")
    assert ".probe" not in str(raised.value)
    assert stack.calls == []


@pytest.mark.asyncio
async def test_sink_reports_a_failed_file_write_naming_the_source_and_folder(
    sink: OperationsSourceSink, host_root: Path
) -> None:
    """A file the sink cannot write raises naming the source and folder, not the file.

    Mutant killed: the ``OSError`` raised as it is, naming the document's file.
    """
    source = await _ready_source(sink)
    (host_root / SOURCE_FOLDER / DOCUMENTS[1].name).mkdir()

    with pytest.raises(HarborUnavailableError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "IsADirectoryError")


@pytest.mark.asyncio
async def test_sink_lists_connections_of_every_type_and_project(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """``sources`` narrows by nothing, so the reset's guard sees every connection.

    Mutants killed: the listing narrowed to local-file connections, or to one project.
    """
    stack.add_connection(TENANT_A, PROJECT.key, "employees")
    stack.add_connection(TENANT_A, PROJECT.key, "wiki", source_type="confluence")
    stack.add_connection(TENANT_A, "another-project", "notes")

    sources = await sink.sources(TENANT)

    assert {source.source_key for source in sources} == {"employees", "wiki", "notes"}


@pytest.mark.asyncio
async def test_sink_ingest_into_a_source_the_stack_does_not_hold_writes_nothing(
    sink: OperationsSourceSink, stack: Stack, host_root: Path
) -> None:
    """Ingesting into a source the stack does not hold names it and writes no file.

    Mutant killed: the files written before the source is known, then a bare not-found.
    """
    await sink.ensure_project(PROJECT)

    with pytest.raises(HarborNotFoundError) as raised:
        await sink.ingest(sink_source(), DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "not held by the stack")
    assert not (host_root / SOURCE_FOLDER).exists()
    assert "start_ingestion" not in stack.operation_ids()


@pytest.mark.asyncio
async def test_sink_names_the_source_when_its_run_cannot_find_it(
    sink: OperationsSourceSink, stack: Stack
) -> None:
    """A source removed between the check and the run start is named in the error.

    Mutant killed: the run start's bare not-found passed through without the source key.
    """
    source = await _ready_source(sink)
    stack.errors["start_ingestion"] = HarborNotFoundError("not found")

    with pytest.raises(HarborNotFoundError) as raised:
        await sink.ingest(source, DOCUMENTS, tenant_id=TENANT)

    _assert_names_only(str(raised.value), "employees", "not held by the stack")


@pytest.mark.parametrize(
    ("read", "late"),
    [
        ("get_ingestion", "harborrag ingestions cancel ing_1"),
        ("search", "did not answer a read"),
        ("get_connection", "did not answer a read"),
    ],
)
@pytest.mark.asyncio
async def test_sink_gives_up_on_a_read_that_never_answers(
    stack: Stack, host_root: Path, read: str, late: str
) -> None:
    """A read the stack never answers is cancelled at the deadline, naming the source.

    Mutant killed: reads awaited without a bound, so a stalled database hangs the reset.
    """
    sink = _short_sink(stack, host_root, _no_pause)
    source = await _ready_source(sink)
    stack.hanging = {read}

    with pytest.raises(HarborDeadlineExceeded) as raised:
        await _bounded(sink.ingest(source, DOCUMENTS, tenant_id=TENANT))

    _assert_names_only(str(raised.value), "employees", late)


@pytest.mark.asyncio
async def test_sink_starts_no_run_once_its_deadline_has_passed(
    sink: OperationsSourceSink, stack: Stack, host_root: Path
) -> None:
    """A second run is not started after the first used up the call's wait.

    Mutant killed: a run started past the deadline, then left running.
    """

    async def oversleep(seconds: float) -> None:
        await asyncio.sleep(seconds + 0.01)

    source = await _ready_source(sink)
    await sink.ingest(source, (*DOCUMENTS, _OLD_NOTE), tenant_id=TENANT)
    stack.run_polls = 0
    starts = stack.operation_ids().count("start_ingestion")
    late = _short_sink(stack, host_root, oversleep)

    with pytest.raises(HarborDeadlineExceeded) as raised:
        await _bounded(late.ingest(source, DOCUMENTS, tenant_id=TENANT))

    _assert_names_only(str(raised.value), "employees", "before its next ingestion could start")
    assert stack.operation_ids().count("start_ingestion") - starts == 1
