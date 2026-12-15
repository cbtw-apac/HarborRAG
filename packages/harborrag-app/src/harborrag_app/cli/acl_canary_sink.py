"""Canary sink that writes the corpus into a running development stack.

Every write goes through the operations the CLI runs in this process: projects,
local-file connections, ingestion runs and searches, as an operator's own commands would.
The documents are files under the hidden folder ``.harborrag-acl-canary`` of the folder
the stack mounts into its workers. Every method refuses a tenant that is not a corpus test
tenant before it calls an operation or touches a file. Errors name source keys, folders,
ingestion IDs and job IDs, never document names or text.

Typical usage example:

    check_canary_folder(docs)
    sink = OperationsSourceSink(
        operations, host_root=docs, worker_root=PurePosixPath("/data/sources")
    )
    outcome = await access_operations.reset_canary(settings, sink, operator=operator)
"""

from __future__ import annotations

import asyncio
import errno
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final

from harborrag_app.cli.local_mode import cli_scope
from harborrag_app.operations.schemas.connections import (
    ConnectionOut,
    ConnectionWriteRequest,
    IngestionOut,
    IngestionStartRequest,
    ProjectWriteRequest,
)
from harborrag_app.operations.schemas.search import SearchRequest
from harborrag_app.operations.scope import ConnectionRef, Scope
from harborrag_core.contracts.errors import (
    HarborAlreadyRunningError,
    HarborConflictError,
    HarborDeadlineExceeded,
    HarborNoIndexedContentError,
    HarborNotFoundError,
    HarborPreconditionFailedError,
    HarborUnavailableError,
    UnknownReferenceError,
)
from harborrag_core.ports.canary import CanarySourceSink, SinkSource
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CanaryCorpus,
    CanaryDocument,
    CanaryProject,
    CanarySource,
    require_test_tenant,
)
from harborrag_runtime.application.ingestion.follower import ENDED_STATUSES

if TYPE_CHECKING:
    from harborrag_app.operations.port import Operations
    from harborrag_app.operations.results import Tagged

CANARY_FOLDER = ".harborrag-acl-canary"
"""Hidden folder, in the folder the workers mount, that holds every canary source's files."""
RUNS_TO_RETIRE = 2
"""Full scans a deleted file can need before its document is retired.

An API-started run keeps an item active until it is missing from two scans in a row,
the default ``missing_threshold`` of ``SourceSubmission``.
"""
_POLL_INTERVAL_SECONDS = 2.0
_PAGE_LIMIT = 100
_SEARCH_TOP_K = 50
_FOLDER_MODE = 0o755
_FILE_MODE = 0o644
_SUCCEEDED = "succeeded"
_DELETING = "deleting"
_SOURCE_TYPE: Final = "local_file"
_WRITE_CHECK_PREFIX = ".harborrag-write-check-"
_PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_MOUNT_HINT = (
    "check that the workers mount the folder LOCAL_SOURCE_PATH names, at the path "
    "HARBORRAG_LOCAL_SOURCE_ROOT gives, then reset again"
)


@dataclass(frozen=True)
class SinkPolling:
    """How long the sink waits for the stack, and how it pauses between reads.

    Attributes:
        wait: Longest one sink call waits, over all its runs and reads. A read that
            does not answer by then is cancelled. A write is never cut short.
        sleep: Pauses for the given seconds between two reads of a run or a removal.
    """

    wait: timedelta = timedelta(minutes=10)
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


@dataclass(frozen=True)
class _Expected:
    """What one ``ingest`` call expects its runs to report.

    Attributes:
        documents: Documents the source must hold, and files each full scan must find.
        written: Files the call created or changed, which the runs must index.
    """

    documents: int
    written: int


class OperationsSourceSink(CanarySourceSink):
    """Canary sink over the operations of a running stack, run in this process.

    A project's ID is its corpus key. A source is a local-file connection named by its
    corpus key, which reads ``<tenant>/<source key>`` under the canary folder. Folders are
    0755 and files 0644, so the workers' own user can read them. ``check_held_sources``
    checks and repairs every tenant's held connections before the reset starts, and
    ``ensure_source`` proves each folder writable before that tenant's keys are revoked.
    ``ingest`` proves what it left: each run scanned every file and succeeded with no
    failed item, the runs indexed every file the call changed, the source holds exactly
    the documents given, and each document's search finds its current text. "Removed"
    means retired and hidden by the final check of every search. The workers delete a
    retired document's points after the run.

    Args:
        operations: The operations the CLI runs in this process, over the stack's stores.
        host_root: The folder the stack mounts into its workers, as this host sees it.
        worker_root: The same folder as the workers see it, their
            ``HARBORRAG_LOCAL_SOURCE_ROOT``.
        polling: How long to wait for the stack, and how to pause between reads.
        corpus: The definition whose test tenants the sink may touch.
    """

    def __init__(
        self,
        operations: Operations,
        *,
        host_root: Path,
        worker_root: PurePosixPath,
        polling: SinkPolling = SinkPolling(),
        corpus: CanaryCorpus = CANARY_CORPUS,
    ) -> None:
        self._operations = operations
        self._host_root = host_root
        self._worker_root = worker_root
        self._polling = polling
        self._corpus = corpus

    async def sources(self, tenant_id: TenantId) -> tuple[SinkSource, ...]:
        """List every connection of the tenant, those being removed included."""
        tenant = require_test_tenant(tenant_id, self._corpus)
        scope = cli_scope(tenant)
        deadline = self._deadline()
        late = f"canary tenant {tenant}: {self._late_read()}"
        held: list[SinkSource] = []
        cursor: str | None = None
        while True:
            listing = self._operations.list_connections(
                scope,
                project_id=None,
                source_type=None,
                status=None,
                scheduled=None,
                limit=_PAGE_LIMIT,
                cursor=cursor,
            )
            page = await self._bounded(listing, deadline, late)
            held.extend(_sink_source(connection) for connection in page.items)
            if page.next_cursor is None:
                return tuple(held)
            cursor = page.next_cursor

    async def ensure_project(self, project: CanaryProject) -> ProjectId:
        """Create the project under its corpus key, unless the tenant already holds it."""
        tenant = require_test_tenant(project.tenant_id, self._corpus)
        scope = cli_scope(tenant)
        late = f"canary project {project.key}: {self._late_read()}"
        try:
            found = await self._bounded(
                self._operations.get_project(scope, project.key), self._deadline(), late
            )
        except HarborNotFoundError:
            body = ProjectWriteRequest(project_name=project.display_name)
            saved = await self._operations.put_project(
                scope, project.key, body, if_match=None, if_none_match="*"
            )
            return ProjectId(saved.body.project_id)
        return ProjectId(found.body.project_id)

    async def ensure_source(self, source: CanarySource, *, tenant_id: TenantId) -> SinkSource:
        """Make the source's folder ready, then create, check or repair its connection.

        The folder is created 0755, and a file is created in it and removed again to prove
        this user can write it. A held connection being removed, or of another source
        type, is refused. One whose folder, ``fail_on_error`` or ``checksum_mode``
        differs is put back as the sink creates it, unless it changed since it was read.

        Args:
            source: Corpus source to hold.
            tenant_id: Tenant that holds the source.

        Returns:
            The source, with the IDs grants name.

        Raises:
            UnknownReferenceError: The tenant does not hold the source's project.
            HarborUnavailableError: This user cannot write the source's folder.
            HarborConflictError: The held connection is being removed or is not a
                local-file connection.
            HarborPreconditionFailedError: The held connection changed during its repair.
        """
        tenant = require_test_tenant(tenant_id, self._corpus)
        self._prepare_folder(self._host_folder(tenant, source.key), source.key)
        source_path = self._worker_root.joinpath(CANARY_FOLDER, *_folder_names(tenant, source.key))
        scope = cli_scope(tenant)
        ref = ConnectionRef(source.project_key, source.key)
        late = f"canary source {source.key}: {self._late_read()}"
        try:
            held = await self._bounded(
                self._operations.get_connection(scope, ref), self._deadline(), late
            )
        except HarborNotFoundError:
            return _sink_source(await self._create_connection(scope, ref, source_path))
        return _sink_source(await self._repaired(scope, held, source_path))

    async def check_held_sources(self) -> None:
        """Check and repair every held corpus connection, in every corpus tenant.

        The reset ensures sources tenant by tenant, after the tenants before were reset
        and their keys revoked. Going through every tenant's corpus connections first
        refuses one being removed, or of another source type, and puts back one whose
        folder, ``fail_on_error`` or ``checksum_mode`` differs, before any key is revoked.
        A source the stack does not hold yet is left to ``ensure_source``.

        Raises:
            HarborConflictError: A held connection is being removed or is not a
                local-file connection. The message names the source key and what to do.
            HarborPreconditionFailedError: A held connection changed during its repair.
        """
        tenants = {project.key: project.tenant_id for project in self._corpus.projects}
        for source in self._corpus.sources:
            tenant = require_test_tenant(tenants[source.project_key], self._corpus)
            source_path = self._worker_root.joinpath(
                CANARY_FOLDER, *_folder_names(tenant, source.key)
            )
            scope = cli_scope(tenant)
            ref = ConnectionRef(source.project_key, source.key)
            late = f"canary source {source.key}: {self._late_read()}"
            try:
                held = await self._bounded(
                    self._operations.get_connection(scope, ref), self._deadline(), late
                )
            except HarborNotFoundError:
                continue
            await self._repaired(scope, held, source_path)

    async def remove_source(self, source: SinkSource, *, tenant_id: TenantId) -> None:
        """Purge the source's connection, wait until it is gone, then delete its files.

        Args:
            source: Source to remove, as ``sources`` or ``ensure_source`` returned it.
            tenant_id: Tenant that holds the source.

        Raises:
            HarborInUseError: A grant still names the source. ``details["grant_ids"]``
                lists the grants, and nothing is removed.
            HarborNotFoundError: The tenant holds no such source.
            HarborDeadlineExceeded: The connection was still there at the deadline. Its
                removal job, named in the message, may have failed. Removing it again
                retries the removal.
            HarborUnavailableError: The source's folder could not be deleted.
        """
        tenant = require_test_tenant(tenant_id, self._corpus)
        folder = self._host_folder(tenant, source.source_key)
        scope = cli_scope(tenant)
        deadline = self._deadline()
        accepted = await self._operations.delete_connection(scope, _ref(source), purge=True)
        await self._wait_until_removed(scope, source, accepted.job_id, deadline)
        try:
            if folder.is_dir():
                shutil.rmtree(folder)
        except OSError as failure:
            raise _folder_error(source.source_key, folder, failure) from failure

    async def ingest(
        self, source: SinkSource, documents: Sequence[CanaryDocument], *, tenant_id: TenantId
    ) -> None:
        """Write the documents' files, drop the others, and scan until the source matches.

        The stack must hold the source before any file is written. Only files whose bytes
        changed are written, so unchanged documents make no new version. Each run reads
        the whole folder. A deleted file's document is retired after two scans in a row
        miss it, so a second run follows when the first leaves the source holding more
        documents than given. One deadline covers every run and read of the call.

        Args:
            source: Source to ingest into.
            documents: Every document the source should hold.
            tenant_id: Tenant that holds the source.

        Raises:
            HarborNotFoundError: The stack does not hold the source.
            HarborAlreadyRunningError: An ingestion of the source is already running.
            HarborUnavailableError: The folder could not be written, a run did not scan
                every file, did not succeed or failed an item, the runs did not index
                every changed file, the source holds other documents than given, or a
                search does not find a document's current text.
            HarborNoIndexedContentError: Nothing is indexed in the tenant.
            HarborDeadlineExceeded: A run had not ended at the deadline, or a read did
                not answer by then. A run is left running, and the message says how to
                cancel it.
        """
        tenant = require_test_tenant(tenant_id, self._corpus)
        folder = self._host_folder(tenant, source.source_key)
        for document in documents:
            _plain_name(document.name)
        scope = cli_scope(tenant)
        deadline = self._deadline()
        await self._require_held(scope, source, deadline)
        written = self._write_files(folder, source.source_key, documents)
        expected = _Expected(len(documents), written)
        await self._scan_until_held(scope, source, expected, deadline)
        await self._require_searchable(scope, source, documents, deadline)

    async def _create_connection(
        self, scope: Scope, ref: ConnectionRef, source_path: PurePosixPath
    ) -> ConnectionOut:
        """Create the local-file connection, a missing project as an unknown reference."""
        try:
            saved = await self._operations.put_connection(
                scope,
                ref,
                _connection_body(ref.connection_id, source_path),
                if_match=None,
                if_none_match="*",
                origin="operator",
            )
        except HarborNotFoundError as missing:
            raise UnknownReferenceError(
                "project not found in tenant", details={"field": "project_id"}
            ) from missing
        return saved.body

    async def _repaired(
        self, scope: Scope, held: Tagged[ConnectionOut], source_path: PurePosixPath
    ) -> ConnectionOut:
        """Return a held connection the sink can use, put back as created where it differs."""
        connection = held.body
        key = connection.connection_id
        _refuse_unusable(connection, scope)
        wanted = _connection_config(source_path)
        if all(connection.config.get(name) == value for name, value in wanted.items()):
            return connection
        ref = ConnectionRef(connection.project_id, key)
        try:
            saved = await self._operations.put_connection(
                scope,
                ref,
                _connection_body(key, source_path),
                if_match=held.etag,
                if_none_match=None,
                origin="operator",
            )
        except HarborPreconditionFailedError as changed:
            raise HarborPreconditionFailedError(
                f"canary source {key} changed while the reset put its settings back; reset again"
            ) from changed
        return saved.body

    async def _require_held(self, scope: Scope, source: SinkSource, deadline: float) -> None:
        """Raise naming the source key unless the stack holds the source."""
        late = f"canary source {source.source_key}: {self._late_read()}"
        try:
            await self._bounded(
                self._operations.get_connection(scope, _ref(source)), deadline, late
            )
        except HarborNotFoundError as missing:
            raise HarborNotFoundError(
                f"canary source {source.source_key} is not held by the stack; reset again"
            ) from missing

    def _write_files(
        self, folder: Path, source_key: str, documents: Sequence[CanaryDocument]
    ) -> int:
        """Write the changed files, delete the unnamed ones, and count the files written."""
        names = {document.name for document in documents}
        try:
            self._make_readable_folders(folder)
            written = sum(
                _write_readable_file(folder / document.name, document.text.encode())
                for document in documents
            )
            for path in folder.iterdir():
                if path.name not in names:
                    _remove(path)
        except OSError as failure:
            raise _folder_error(source_key, folder, failure) from failure
        return written

    async def _wait_until_removed(
        self, scope: Scope, source: SinkSource, job_id: str, deadline: float
    ) -> None:
        """Read the connection until it is gone, never deleting it again."""
        late = (
            f"canary source {source.source_key} is still being removed after "
            f"{self._polling.wait}; its removal job {job_id} may have failed, and resetting "
            "again retries it"
        )
        while True:
            try:
                await self._bounded(
                    self._operations.get_connection(scope, _ref(source)), deadline, late
                )
            except HarborNotFoundError:
                return
            if not await self._pause(deadline):
                raise HarborDeadlineExceeded(late)

    async def _scan_until_held(
        self, scope: Scope, source: SinkSource, expected: _Expected, deadline: float
    ) -> None:
        """Run full scans until the source holds the documents, at most twice."""
        key = source.source_key
        late = f"canary source {key}: {self._late_read()}"
        processed = 0
        for _ in range(RUNS_TO_RETIRE):
            run = await self._run_to_end(scope, source, deadline)
            _require_clean(run, key)
            _require_whole_scan(run, key, expected.documents)
            processed += run.counters.processed
            held = await self._bounded(
                self._operations.get_connection(scope, _ref(source)), deadline, late
            )
            documents = held.body.stats.documents
            if documents == expected.documents:
                _require_indexed(processed, expected.written, key)
                return
            if documents is None or documents < expected.documents:
                raise HarborUnavailableError(
                    f"canary source {key} holds {documents} documents after ingestion "
                    f"{run.ingestion_id}, not {expected.documents}; run a forced sync of the "
                    "connection, then reset again"
                )
        raise HarborUnavailableError(
            f"canary source {key} still holds other documents after {RUNS_TO_RETIRE} runs; "
            "run a forced sync of the connection, then reset again"
        )

    async def _run_to_end(self, scope: Scope, source: SinkSource, deadline: float) -> IngestionOut:
        """Start a full scan of the source and read it until it has ended."""
        key = source.source_key
        if time.monotonic() >= deadline:
            raise HarborDeadlineExceeded(
                f"canary source {key}: the reset's wait of {self._polling.wait} ran out "
                "before its next ingestion could start; reset again"
            )
        request = IngestionStartRequest(project_id=source.project_id, connection_id=key)
        try:
            started = await self._operations.start_ingestion(scope, request)
        except HarborAlreadyRunningError as running:
            raise HarborAlreadyRunningError(
                f"an ingestion of canary source {key} is already running; "
                "let it end or cancel it, then reset again",
                details=running.details,
            ) from running
        except HarborNotFoundError as missing:
            raise HarborNotFoundError(
                f"canary source {key} is not held by the stack; reset again"
            ) from missing
        run = started.body
        late = (
            f"canary source {key}: ingestion {run.ingestion_id} has not ended after "
            f"{self._polling.wait} and is left running; cancel it with `harborrag ingestions "
            f"cancel {run.ingestion_id} --tenant {scope.tenant_id}`, then reset again"
        )
        while run.status not in ENDED_STATUSES:
            if not await self._pause(deadline):
                raise HarborDeadlineExceeded(late)
            run = await self._bounded(
                self._operations.get_ingestion(scope, run.ingestion_id), deadline, late
            )
        return run

    async def _require_searchable(
        self,
        scope: Scope,
        source: SinkSource,
        documents: Sequence[CanaryDocument],
        deadline: float,
    ) -> None:
        """Raise unless each document's sparse search returns a passage with its text.

        Each document needs its own hit, from a document no other one claimed, whose text
        holds the document's current text. Old text still indexed fails the check.
        """
        key = source.source_key
        late = f"canary source {key}: {self._late_read()}"
        claimed: set[str] = set()
        for document in documents:
            request = SearchRequest(
                query=document.text,
                source_ids=[source.source_id],
                lane="sparse",
                top_k=_SEARCH_TOP_K,
            )
            try:
                response = await self._bounded(
                    self._operations.search(scope, request), deadline, late
                )
            except HarborNoIndexedContentError as empty:
                raise HarborNoIndexedContentError(
                    f"canary source {key} cannot be searched: nothing is indexed in the tenant"
                ) from empty
            wanted = _normalized(document.text)
            match = next(
                (
                    hit.document_id
                    for hit in response.items
                    if hit.document_id not in claimed and wanted in _normalized(hit.text)
                ),
                None,
            )
            if match is not None:
                claimed.add(match)
        if len(claimed) != len(documents):
            raise HarborUnavailableError(
                f"canary source {key}: searches find the current text of {len(claimed)} of "
                f"its {len(documents)} documents; run a forced sync of the connection, then "
                "reset again"
            )

    async def _bounded[T](self, read: Awaitable[T], deadline: float, late: str) -> T:
        """Await one read of the stack, cancelled at the deadline with ``late`` as error.

        Only reads go through here. Cancelling one changes nothing on the stack.
        """
        try:
            async with asyncio.timeout(max(deadline - time.monotonic(), 0.0)) as limit:
                return await read
        except TimeoutError as timed_out:
            if limit.expired():
                raise HarborDeadlineExceeded(late) from timed_out
            raise

    def _late_read(self) -> str:
        """Return the end of the message for a read the stack did not answer in time."""
        return (
            f"the stack did not answer a read within {self._polling.wait}; check that its "
            "database is up, then reset again"
        )

    def _host_folder(self, tenant: TenantId, source_key: str) -> Path:
        """Return the source's folder on this host, refusing a key that is not plain."""
        return self._host_root.joinpath(CANARY_FOLDER, *_folder_names(tenant, source_key))

    def _prepare_folder(self, folder: Path, source_key: str) -> None:
        """Create the source's folders 0755 and prove this user can write the last one."""
        try:
            self._make_readable_folders(folder)
            _check_can_create(folder)
            _check_owned_entries(folder)
        except OSError as failure:
            raise _folder_error(source_key, folder, failure) from failure

    def _make_readable_folders(self, folder: Path) -> None:
        """Create each folder from the canary folder down to ``folder``, all 0755."""
        current = self._host_root
        for part in folder.relative_to(self._host_root).parts:
            current = current / part
            current.mkdir(exist_ok=True)
            _set_mode(current, _FOLDER_MODE)

    def _deadline(self) -> float:
        """Return the monotonic time at which the current call gives up."""
        return time.monotonic() + self._polling.wait.total_seconds()

    async def _pause(self, deadline: float) -> bool:
        """Sleep one poll interval, cut short at the deadline, or return ``False``."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        await self._polling.sleep(min(_POLL_INTERVAL_SECONDS, remaining))
        return True


def check_canary_folder(host_root: Path) -> None:
    """Prove this user can write the canary folder and every folder in it.

    A file is created in each folder and removed again, and an entry another user owns
    is refused. Before the first reset, when the canary folder does not exist yet,
    ``host_root`` is checked instead, since the canary folder is created there.

    Args:
        host_root: The folder the stack mounts into its workers, as this host sees it.

    Raises:
        HarborUnavailableError: A folder cannot be written. The message names it.
    """
    canary = host_root / CANARY_FOLDER
    if not canary.is_dir():
        folders = [host_root]
    else:
        below = sorted(
            path for path in canary.rglob("*") if path.is_dir() and not path.is_symlink()
        )
        folders = [canary, *below]
    for folder in folders:
        try:
            _check_can_create(folder)
            if folder != host_root:
                _check_owned_entries(folder)
        except OSError as failure:
            raise HarborUnavailableError(
                f"cannot write {folder} ({_failure_name(failure)}); make it and everything in "
                "it writable by this user, then reset again"
            ) from failure


def _check_can_create(folder: Path) -> None:
    """Create a file in ``folder`` and remove it, raising ``OSError`` if either fails."""
    descriptor, probe = tempfile.mkstemp(dir=folder, prefix=_WRITE_CHECK_PREFIX)
    os.close(descriptor)
    os.unlink(probe)


def _check_owned_entries(folder: Path) -> None:
    """Refuse an entry of ``folder`` that another user owns.

    This user could neither rewrite such an entry nor set its mode.

    Args:
        folder: Folder whose entries this user must own.

    Raises:
        PermissionError: An entry of the folder belongs to another user.
    """
    owner = os.geteuid()
    if any(path.lstat().st_uid != owner for path in folder.iterdir()):
        raise PermissionError(errno.EPERM, "an entry belongs to another user")


def _folder_error(source_key: str, folder: Path, failure: OSError) -> HarborUnavailableError:
    """Return the error for a source folder this user could not write, naming no file."""
    return HarborUnavailableError(
        f"canary source {source_key}: cannot write its folder {folder} "
        f"({_failure_name(failure)}); make it writable by this user, then reset again"
    )


def _failure_name(failure: OSError) -> str:
    """Return an ``OSError``'s type and reason, without the file name it may carry."""
    return f"{type(failure).__name__}: {failure.strerror or 'no reason given'}"


def _refuse_unusable(connection: ConnectionOut, scope: Scope) -> None:
    """Refuse a held connection being removed, or not a local-file one, naming the fix."""
    key = connection.connection_id
    if connection.status == _DELETING:
        raise HarborConflictError(
            f"canary source {key} is being removed; wait until `harborrag connections get "
            f"{connection.connection_ref} --tenant {scope.tenant_id}` finds nothing, then "
            "reset again"
        )
    if connection.source_type != _SOURCE_TYPE:
        raise HarborConflictError(
            f"canary source {key} is a {connection.source_type} connection, not a "
            f"local-file one; delete it with `harborrag connections delete "
            f"{connection.connection_ref} --purge --tenant {scope.tenant_id} --yes`, then "
            "reset again"
        )


def _require_clean(run: IngestionOut, source_key: str) -> None:
    """Raise unless the run succeeded with no failed item.

    A partial run also reads ``succeeded``, so its failed count decides.
    """
    if run.status == _SUCCEEDED and run.counters.failed == 0:
        return
    raise HarborUnavailableError(
        f"canary source {source_key}: ingestion {run.ingestion_id} ended {run.status} with "
        f"{run.counters.failed} failed items, error category {run.error_category or 'none'}; "
        f"see `harborrag ingestions get {run.ingestion_id} --tenant {run.tenant_id}`, then "
        "reset again"
    )


def _require_whole_scan(run: IngestionOut, source_key: str, expected: int) -> None:
    """Raise unless the run found exactly ``expected`` files and settled each of them.

    A worker that reads an empty or another folder than this host wrote finds other files.
    """
    counters = run.counters
    settled = counters.processed + counters.skipped + counters.failed
    if counters.discovered == expected and settled == expected:
        return
    raise HarborUnavailableError(
        f"canary source {source_key}: ingestion {run.ingestion_id} found "
        f"{counters.discovered} files and settled {settled}, not {expected}; {_MOUNT_HINT}"
    )


def _require_indexed(processed: int, written: int, source_key: str) -> None:
    """Raise unless the runs indexed at least the files the call wrote.

    A worker that reads an older copy of the folder finds every file unchanged.
    """
    if processed >= written:
        return
    raise HarborUnavailableError(
        f"canary source {source_key}: its runs indexed {processed} of the {written} files "
        "this reset changed; reset again, and if it fails the same way, "
        f"{_MOUNT_HINT.removesuffix(', then reset again')}"
    )


def _connection_config(source_path: PurePosixPath) -> dict[str, object]:
    """Return the settings every canary connection holds."""
    return {"source_path": str(source_path), "fail_on_error": True, "checksum_mode": "sha256"}


def _connection_body(source_key: str, source_path: PurePosixPath) -> ConnectionWriteRequest:
    """Return the local-file connection the sink creates, or puts back, for a source."""
    return ConnectionWriteRequest(
        source_type=_SOURCE_TYPE,
        name=source_key,
        credentials={},
        config=_connection_config(source_path),
    )


def _normalized(text: str) -> str:
    """Return ``text`` with each run of whitespace turned into one space."""
    return " ".join(text.split())


def _folder_names(tenant: TenantId, source_key: str) -> tuple[str, str]:
    """Return the tenant's and the source's folder names, each a plain file name."""
    return _plain_name(tenant), _plain_name(source_key)


def _plain_name(name: str) -> str:
    """Return ``name`` when it is a plain file name, with no path or leading dot in it.

    Args:
        name: A tenant ID, source key or document name that becomes one path part.

    Returns:
        The name, unchanged.

    Raises:
        ValueError: ``name`` holds a path separator, starts with a dot or is empty.
    """
    if _PLAIN_NAME.fullmatch(name) is None:
        raise ValueError("canary source keys and document names must each be a plain file name")
    return name


def _write_readable_file(path: Path, data: bytes) -> bool:
    """Write ``data`` unless the file already holds it, then make the file 0644.

    Args:
        path: The document's file.
        data: The bytes the file must hold.

    Returns:
        Whether the file was written.
    """
    unchanged = path.is_file() and path.read_bytes() == data
    if not unchanged:
        path.write_bytes(data)
    _set_mode(path, _FILE_MODE)
    return not unchanged


def _set_mode(path: Path, mode: int) -> None:
    """Give ``path`` exactly ``mode``, whatever the umask gave it when it was created."""
    if stat.S_IMODE(path.stat().st_mode) != mode:
        path.chmod(mode)


def _remove(path: Path) -> None:
    """Delete a file, link or folder the source no longer names."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _sink_source(connection: ConnectionOut) -> SinkSource:
    """Return a connection as the reset sees it: its key and the IDs grants name."""
    return SinkSource(
        connection.connection_id, ProjectId(connection.project_id), SourceId(connection.source_id)
    )


def _ref(source: SinkSource) -> ConnectionRef:
    """Return the connection reference of a source the sink holds."""
    return ConnectionRef(source.project_id, source.source_key)
