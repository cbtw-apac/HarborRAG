"""A stateful stand-in for a running stack's operations, for the canary tests.

``Stack`` keeps projects, connections, runs and an index the way the stack does. A run
scans the connection's folder when it starts, as the worker reads the files mounted at
``/data/sources``. A document whose file is gone stays active until ``missing_threshold``
scans in a row have missed it. The run's counters follow what it read. A search ranks the
indexed documents of the named sources by the words they share with the query. Knobs make
the stack fail the ways the real one can: files the scan does not see (``unreadable``),
files it reads but keeps no document for (``dropped``), documents whose new text never
reaches the index (``stale_index``), documents no search finds (``unsearchable``), and
reads that never answer (``hanging``). With an access store, projects and sources are
registered there too, so an in-memory reset can grant on them.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from cli_fakes import Call, FakeOperations

from harborrag_app.cli.acl_canary_sink import CANARY_FOLDER
from harborrag_app.operations import Accepted, ConnectionRef, Saved, Scope, Tagged
from harborrag_app.operations.schemas.connections import (
    ConnectionOut,
    ConnectionPage,
    ConnectionStatsOut,
    ConnectionWriteRequest,
    CountersOut,
    IngestionOut,
    IngestionStartRequest,
    JobAcceptedOut,
    LastIngestionOut,
    LinksOut,
    ProjectOut,
    ProjectWriteRequest,
    TriggeredByOut,
)
from harborrag_app.operations.schemas.search import (
    SearchCitation,
    SearchHit,
    SearchRequest,
    SearchResponse,
)
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborInUseError,
    HarborNotFoundError,
    HarborPreconditionFailedError,
)
from harborrag_core.ports.canary import SinkSource
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.canary_corpus import CANARY_CORPUS, TENANT_A, canary_documents
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import (
    AccessAdminOptions,
    AccessAdminService,
    AccessService,
    AccessServiceOptions,
)
from harborrag_runtime.application.ingestion.follower import ENDED_STATUSES

WORKER_ROOT = PurePosixPath("/data/sources")
STAMP = datetime(2026, 12, 1, tzinfo=UTC)
TENANT = TenantId(TENANT_A)
EMPLOYEES = next(source for source in CANARY_CORPUS.sources if source.key == "employees")
PROJECT = next(
    project for project in CANARY_CORPUS.projects if project.key == EMPLOYEES.project_key
)
DOCUMENTS = canary_documents(EMPLOYEES)
SOURCE_FOLDER = f"{CANARY_FOLDER}/{TENANT_A}/employees"
_WORD = re.compile(r"[a-z0-9]+")


@dataclass
class Held:
    """One connection the stack holds.

    Attributes:
        out: The connection as the operations return it, without its stats and status.
        active: Text and consecutive missed scans of each active document, by file name.
        indexed: Text the index holds for each searchable document, by file name.
        status: ``active``, or ``deleting`` once a removal started.
        removal_polls: Reads left before a started removal ends; ``None`` while none runs.
        endless_removal: The started removal never ends.
        version: Revision the connection's ETag names.
    """

    out: ConnectionOut
    active: dict[str, tuple[str, int]] = field(default_factory=dict)
    indexed: dict[str, str] = field(default_factory=dict)
    status: str = "active"
    removal_polls: int | None = None
    endless_removal: bool = False
    version: int = 1

    @property
    def etag(self) -> str:
        """The ETag of the connection's current revision."""
        return f'W/"rev-{self.version}"'


@dataclass
class Run:
    """One ingestion run and the reads left before it ends.

    Attributes:
        out: The run as it reads once ended.
        polls_left: Reads that still answer ``running``. ``None`` keeps it running.
    """

    out: IngestionOut
    polls_left: int | None

    @property
    def status(self) -> str:
        """The run's status as it reads now."""
        return self.out.status if self.polls_left == 0 else "running"


class Stack(FakeOperations):
    """Operations of a stack whose worker scans the sink's files, with failure knobs.

    Args:
        host_root: The folder the worker's ``/data/sources`` shows.
        store: Access store to register projects and sources in, or ``None``.
    """

    def __init__(self, host_root: Path, store: InMemoryAccessStore | None = None) -> None:
        """Start with an empty stack and a worker that finishes on the first poll."""
        super().__init__()
        self.host_root = host_root
        self.store = store
        self.projects: set[tuple[str, str]] = set()
        self.held: dict[tuple[str, str, str], Held] = {}
        self.runs: dict[str, Run] = {}
        self.run_polls: int | None = 1
        self.run_status = "succeeded"
        self.run_failed = 0
        self.missing_threshold = 2
        self.unreadable: set[str] = set()
        self.dropped: set[str] = set()
        self.searchable = True
        self.unsearchable: set[str] = set()
        self.stale_index: set[str] = set()
        self.removal_polls: int | None = 1
        self.page_size = 100
        self.hanging: set[str] = set()

    def operation_ids(self) -> list[str]:
        """Return the name of each operation called, in order."""
        return [call.operation_id for call in self.calls]

    def add_connection(
        self,
        tenant_id: str,
        project_id: str,
        connection_id: str,
        *,
        source_type: str = "local_file",
        config: dict[str, Any] | None = None,
    ) -> Held:
        """Store a connection directly, as an earlier run or another user would have."""
        out = _connection(tenant_id, project_id, connection_id, config or {}, source_type)
        held = Held(out)
        self.held[(tenant_id, project_id, connection_id)] = held
        return held

    def add_run(self, held: Held, status: str) -> str:
        """Store a run of a held connection that stays in one status.

        Args:
            held: The connection the run belongs to.
            status: The ingestion status the run reads as, such as ``paused``.

        Returns:
            The run's ID.
        """
        ingestion_id = f"ing_{len(self.runs) + 1}"
        counters = CountersOut(discovered=0, processed=0, skipped=0, failed=0)
        self.runs[ingestion_id] = Run(_ingestion(held.out, ingestion_id, status, counters), 0)
        return ingestion_id

    def connection(self, tenant_id: str, project_id: str, connection_id: str) -> Held:
        """Return a held connection, or raise ``HarborNotFoundError`` as the stack does."""
        held = self.held.get((tenant_id, project_id, connection_id))
        if held is None:
            raise HarborNotFoundError("not found")
        return held

    def _record(self, name: str, *args: object, **kwargs: object) -> None:
        self.calls.append(Call(name, args, kwargs))
        if name in self.errors:
            raise self.errors[name]

    async def _read(self, name: str, *args: object, **kwargs: object) -> None:
        """Record a read, then never answer it while ``hanging`` names the operation."""
        self._record(name, *args, **kwargs)
        if name in self.hanging:
            await asyncio.Event().wait()

    async def get_project(self, scope: Scope, project_id: str) -> Tagged[ProjectOut]:
        """Return a project the tenant holds, or raise ``HarborNotFoundError``."""
        await self._read("get_project", scope, project_id)
        if (scope.tenant_id, project_id) not in self.projects:
            raise HarborNotFoundError("not found")
        return Tagged(_project(scope.tenant_id, project_id), 'W/"rev-1"')

    async def put_project(
        self,
        scope: Scope,
        project_id: str,
        body: ProjectWriteRequest,
        *,
        if_match: str | None,
        if_none_match: str | None,
    ) -> Saved[ProjectOut]:
        """Create the project, registering it in the access store if there is one."""
        self._record(
            "put_project", scope, project_id, body, if_match=if_match, if_none_match=if_none_match
        )
        self.projects.add((scope.tenant_id, project_id))
        if self.store is not None:
            self.store.add_project(TenantId(scope.tenant_id), ProjectId(project_id))
        return Saved(_project(scope.tenant_id, project_id), 'W/"rev-1"', created=True)

    async def list_connections(self, scope: Scope, **filters: object) -> ConnectionPage:
        """Return one page of the tenant's connections that pass every filter given."""
        await self._read("list_connections", scope, **filters)
        held = [
            item
            for key, item in sorted(self.held.items())
            if key[0] == scope.tenant_id and _passes(item, filters)
        ]
        cursor, limit = filters["cursor"], filters["limit"]
        start = int(cursor) if isinstance(cursor, str) else 0
        end = start + min(limit if isinstance(limit, int) else self.page_size, self.page_size)
        return ConnectionPage(
            items=[self._view(item) for item in held[start:end]],
            next_cursor=str(end) if end < len(held) else None,
        )

    async def get_connection(self, scope: Scope, ref: ConnectionRef) -> Tagged[ConnectionOut]:
        """Return a held connection, whose removal ends after ``removal_polls`` reads."""
        await self._read("get_connection", scope, ref)
        key = (scope.tenant_id, ref.project_id, ref.connection_id)
        held = self.connection(*key)
        if held.removal_polls is not None and not held.endless_removal:
            if held.removal_polls <= 0:
                del self.held[key]
                raise HarborNotFoundError("not found")
            held.removal_polls -= 1
        return Tagged(self._view(held), held.etag)

    async def put_connection(
        self,
        scope: Scope,
        ref: ConnectionRef,
        body: ConnectionWriteRequest,
        **kwargs: object,
    ) -> Saved[ConnectionOut]:
        """Create or replace a connection, honouring ``if_match`` and ``if_none_match``."""
        self._record("put_connection", scope, ref, body, **kwargs)
        if (scope.tenant_id, ref.project_id) not in self.projects:
            raise HarborNotFoundError("project not found")
        key = (scope.tenant_id, ref.project_id, ref.connection_id)
        held = self.held.get(key)
        _check_preconditions(held, kwargs)
        out = _connection(*key, body.config, body.source_type)
        if held is None:
            held = self.held[key] = Held(out)
        else:
            held.out = out.model_copy(update={"source_id": held.out.source_id})
            held.version += 1
        if self.store is not None:
            self.store.put_source(
                TenantId(scope.tenant_id), ProjectId(ref.project_id), SourceId(held.out.source_id)
            )
        return Saved(self._view(held), held.etag, created=held.version == 1)

    async def delete_connection(
        self, scope: Scope, ref: ConnectionRef, *, purge: bool
    ) -> JobAcceptedOut:
        """Start a removal, refused while a grant in the access store names the source."""
        self._record("delete_connection", scope, ref, purge=purge)
        held = self.connection(scope.tenant_id, ref.project_id, ref.connection_id)
        if self.store is not None:
            grants = await self.store.grants_naming(
                TenantId(scope.tenant_id),
                project_id=ProjectId(ref.project_id),
                source_id=SourceId(held.out.source_id),
            )
            if grants:
                raise HarborInUseError("a grant names it", details={"grant_ids": list(grants)})
        held.status = "deleting"
        held.removal_polls = self.removal_polls or 0
        held.endless_removal = self.removal_polls is None
        return JobAcceptedOut(job_id="job_7")

    async def start_ingestion(
        self, scope: Scope, body: IngestionStartRequest
    ) -> Accepted[IngestionOut]:
        """Scan the connection's folder now and return the run as queued."""
        self._record("start_ingestion", scope, body)
        held = self.connection(scope.tenant_id, body.project_id, body.connection_id)
        if held.status == "deleting":
            raise HarborConflictError("the connection is being removed")
        counters = self._scan(held)
        ingestion_id = f"ing_{len(self.runs) + 1}"
        ended = _ingestion(held.out, ingestion_id, self.run_status, counters)
        self.runs[ingestion_id] = Run(ended, self.run_polls)
        queued = ended.model_copy(update={"status": "queued"})
        return Accepted(queued, f"/v1/admin/ingestions/{ingestion_id}")

    async def get_ingestion(self, scope: Scope, ingestion_id: str) -> IngestionOut:
        """Return the run, still ``running`` until its reads run out."""
        await self._read("get_ingestion", scope, ingestion_id)
        run = self.runs[ingestion_id]
        if run.polls_left is None:
            return run.out.model_copy(update={"status": "running"})
        if run.polls_left > 0:
            run.polls_left -= 1
            return run.out.model_copy(update={"status": "running"})
        return run.out

    async def search(self, scope: Scope, body: SearchRequest) -> SearchResponse:
        """Rank the indexed documents of the named sources by the words they share."""
        await self._read("search", scope, body)
        words = set(_WORD.findall(body.query.lower()))
        ranked = sorted(
            (-len(words & set(_WORD.findall(text.lower()))), name, text)
            for held in self.held.values()
            if held.out.tenant_id == scope.tenant_id
            and (body.source_ids is None or held.out.source_id in body.source_ids)
            for name, text in held.indexed.items()
            if self.searchable and name not in self.unsearchable
        )
        hits = [hit(name, text) for overlap, name, text in ranked if overlap < 0]
        return SearchResponse(items=hits[: body.top_k])

    def _view(self, held: Held) -> ConnectionOut:
        stats = ConnectionStatsOut(
            documents=len(held.active), chunks=None, entities=None, errors=None
        )
        return held.out.model_copy(
            update={
                "status": held.status,
                "stats": stats,
                "last_ingestion": self._last_ingestion(held.out),
            }
        )

    def _last_ingestion(self, connection: ConnectionOut) -> LastIngestionOut | None:
        """Return the connection's latest run as it reads now, or ``None`` before its first."""
        runs = [
            run
            for run in self.runs.values()
            if (run.out.tenant_id, run.out.project_id, run.out.connection_id)
            == (connection.tenant_id, connection.project_id, connection.connection_id)
        ]
        if not runs:
            return None
        latest = runs[-1]
        return LastIngestionOut(
            ingestion_id=latest.out.ingestion_id,
            status=latest.status,
            finished_at=latest.out.finished_at if latest.status in ENDED_STATUSES else None,
        )

    def _scan(self, held: Held) -> CountersOut:
        """Read the connection's folder as the worker would, and return the run's counters."""
        source_path = PurePosixPath(str(held.out.config.get("source_path", WORKER_ROOT)))
        folder = self.host_root.joinpath(*source_path.relative_to(WORKER_ROOT).parts)
        files = {
            path.name: path.read_text(encoding="utf-8")
            for path in (sorted(folder.iterdir()) if folder.is_dir() else [])
            if path.is_file() and not path.name.startswith(".") and path.name not in self.unreadable
        }
        changed = [name for name, text in files.items() if held.indexed.get(name) != text]
        for name, (text, missed) in list(held.active.items()):
            if name in files:
                continue
            if missed + 1 >= self.missing_threshold:
                del held.active[name]
                held.indexed.pop(name, None)
            else:
                held.active[name] = (text, missed + 1)
        for name, text in files.items():
            if name in self.dropped:
                continue
            held.active[name] = (text, 0)
            if name not in self.stale_index:
                held.indexed[name] = text
        failed = min(self.run_failed, len(files))
        return CountersOut(
            discovered=len(files),
            processed=max(len(changed) - failed, 0),
            skipped=len(files) - len(changed),
            failed=failed,
        )


@dataclass(frozen=True)
class InMemoryAccess:
    """An access service and an admin service over one in-memory store.

    Attributes:
        store: The permission store both services use.
        access: Resolves keys to callers.
        admin: Applies the reset's access changes.
    """

    store: InMemoryAccessStore
    access: AccessService
    admin: AccessAdminService


def in_memory_access() -> InMemoryAccess:
    """Return an empty dev store with an access service and an admin service over it."""
    store = InMemoryAccessStore()
    access = AccessService(store, AccessServiceOptions(environment="dev"))
    admin = AccessAdminService(
        store, store, AccessAdminOptions(environment="dev"), forget_key=access.forget_key
    )
    return InMemoryAccess(store, access, admin)


def deny_creation(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """Make the OS refuse file creation in one directory, even for privileged CI users."""
    open_file = os.open

    def guarded_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if (
            flags & os.O_CREAT
            and dir_fd is not None
            and os.path.samestat(os.fstat(dir_fd), folder.stat())
        ):
            raise PermissionError(13, "Permission denied", ".probe-name")
        return open_file(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", guarded_open)


def hermetic_cli(cli_project: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the CLI in ``cli_project`` with a ``docs`` folder and no user settings.

    The workers' source root is ``/data/sources``, and ``env/.env.connector`` names
    ``docs`` as ``LOCAL_SOURCE_PATH``. The ``harborrag`` logger prints nothing.
    """
    monkeypatch.chdir(cli_project)
    dsn = "postgresql+asyncpg://u:p@127.0.0.1:1/never"
    management = cli_project / "management.dsn"
    management.touch(mode=0o600)
    management.write_text(dsn, encoding="utf-8")
    monkeypatch.setenv("HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE", str(management))
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", dsn)
    monkeypatch.delenv("HARBORRAG_ACCESS_DB_URL", raising=False)
    monkeypatch.setenv("HOME", str(home))
    for name in (
        "HARBORRAG_TENANT_ID",
        "HARBORRAG_OUTPUT",
        "HARBORRAG_PROFILE",
        "HARBORRAG_LOG_LEVEL",
        "LOCAL_SOURCE_PATH",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HARBORRAG_LOCAL_SOURCE_ROOT", str(WORKER_ROOT))
    monkeypatch.setattr(logging.getLogger("harborrag"), "handlers", [])
    (cli_project / "docs").mkdir()
    (cli_project / "env").mkdir()
    (cli_project / "env" / ".env.connector").write_text(
        "LOCAL_SOURCE_PATH=./docs\n", encoding="utf-8"
    )


def hit(name: str, text: str) -> SearchHit:
    """Return a search hit of the document ``name`` with ``text`` as its passage."""
    return SearchHit(
        evidence_id=f"ev-{name}",
        document_id=f"doc-{name}",
        document_version_id=f"ver-{name}",
        score=1.0,
        relevance=None,
        text=text,
        section_path=[],
        citation=SearchCitation(title=None, locator={}),
    )


def sink_source(key: str = "employees") -> SinkSource:
    """Return the canary project's source ``key`` as the sink reports it."""
    return SinkSource(key, ProjectId(PROJECT.key), SourceId(f"src_{key}"))


def _passes(held: Held, filters: dict[str, object]) -> bool:
    """Tell whether a held connection passes ``list_connections``'s filters."""
    wanted = {
        "project_id": held.out.project_id,
        "source_type": held.out.source_type,
        "status": held.status,
    }
    if filters.get("scheduled"):
        return False
    return all(filters.get(name) in (None, value) for name, value in wanted.items())


def _check_preconditions(held: Held | None, kwargs: dict[str, object]) -> None:
    """Refuse a create-only write over a held connection, or a stale ``if_match``."""
    if kwargs.get("if_none_match") == "*" and held is not None:
        raise HarborPreconditionFailedError("the connection exists")
    if_match = kwargs.get("if_match")
    if if_match is not None and (held is None or if_match != held.etag):
        raise HarborPreconditionFailedError("the connection changed")


def _connection(
    tenant_id: str, project_id: str, connection_id: str, config: dict[str, Any], source_type: str
) -> ConnectionOut:
    return ConnectionOut(
        tenant_id=tenant_id,
        project_id=project_id,
        connection_id=connection_id,
        source_type=source_type,
        connection_ref=f"{project_id}/{connection_id}",
        source_id=f"src_{connection_id}",
        name=connection_id,
        credentials={},
        config=config,
        advanced={},
        status="active",
        last_ingestion=None,
        next_run_at=None,
        stats=ConnectionStatsOut(documents=0, chunks=None, entities=None, errors=None),
        created_by="cli:alex",
        updated_by="cli:alex",
        created_at=STAMP,
        updated_at=STAMP,
    )


def _project(tenant_id: str, project_id: str) -> ProjectOut:
    return ProjectOut(
        project_id=project_id,
        tenant_id=tenant_id,
        project_name=project_id,
        project_description=None,
        connection_count=0,
        document_count=0,
        created_at=STAMP,
        updated_at=STAMP,
    )


def _ingestion(
    connection: ConnectionOut, ingestion_id: str, status: str, counters: CountersOut
) -> IngestionOut:
    return IngestionOut(
        ingestion_id=ingestion_id,
        tenant_id=connection.tenant_id,
        project_id=connection.project_id,
        connection_id=connection.connection_id,
        mode="incremental",
        status=status,
        counters=counters,
        stages=[],
        error_category="parse_error" if counters.failed else None,
        triggered_by=TriggeredByOut(principal_type="user", principal_id="cli:alex"),
        settings_revision="",
        connection_revision=None,
        workflow_id=f"wf-{ingestion_id}",
        run_id=ingestion_id,
        trace_id="",
        links=LinksOut(temporal="", grafana="", langfuse=""),
        created_at=STAMP,
        finished_at=STAMP,
    )
