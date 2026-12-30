"""SqlConnectionRepository and the 0041 connection migration against SQLite."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from harborrag_adapters.repositories.database.control_plane.connections import (
    SqlConnectionRepository,
    SqlConnectionRevisionRepository,
)
from harborrag_adapters.repositories.database.control_plane.migrations import (
    _build_config,
    run_migrations,
)
from harborrag_adapters.repositories.database.control_plane.projects import SqlProjectRepository
from harborrag_adapters.repositories.database.control_plane.schedules import (
    SqlScheduleRepository,
)
from harborrag_adapters.repositories.database.control_plane.session import SessionFactory
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborPreconditionFailedError,
    HarborValidationError,
)
from harborrag_core.domain.connection import Connection, ConnectionBuilder, ConnectionStatus
from harborrag_core.domain.connection_snapshot import ConnectionSnapshot
from harborrag_core.domain.project import Project
from harborrag_core.domain.schedule import Schedule, SchedulePause

pytestmark = [pytest.mark.integration, pytest.mark.whitebox]


async def _projects(sessions: SessionFactory, *pairs: tuple[str, str]) -> None:
    repository = SqlProjectRepository(sessions)
    for tenant_id, project_id in pairs:
        await repository.create(
            Project(id=project_id, tenant_id=tenant_id, name=project_id, collection=project_id)
        )


def _connection(
    connection_id: str, *, project_id: str = "demo", tenant_id: str = "acme"
) -> Connection:
    return (
        ConnectionBuilder.for_new(
            tenant_id=tenant_id, project_id=project_id, connection_id=connection_id
        )
        .source_type("jira")
        .credentials(
            {
                "base_url": "https://acme.atlassian.net",
                "api_token": {"secret_ref": "secret://db/a"},
            }
        )
        .config({"jql": "project = DEMO"})
        .tuning({"requests_per_minute": 600})
        .secret_refs(["secret://db/a"])
        .actor("u_alex")
        .build()
    )


@pytest.mark.asyncio
async def test_put_creates_then_overwrites_and_reads_back_every_field(
    sessions: SessionFactory,
) -> None:
    """Every field of a connection reads back after its creation and an overwrite."""
    await _projects(sessions, ("acme", "demo"))
    repository = SqlConnectionRepository(sessions)

    created, outcome = await repository.put(_connection("demo-tickets"))
    assert (outcome, created.version) == ("created", 1)
    fetched = await repository.get(
        tenant_id="acme", project_id="demo", connection_id="demo-tickets"
    )
    assert fetched == created
    assert await repository.get_by_source_key(tenant_id="acme", source_key="demo/demo-tickets") == (
        created
    )
    assert await repository.get_by_id(created.id, tenant_ids=frozenset({"acme"})) == created

    changed = (
        ConnectionBuilder.from_existing(created)
        .name("DEMO tickets")
        .config({"jql": "project = HR"})
        .actor("u_ops")
        .build()
    )
    stored, outcome = await repository.put(changed, expected_version=1)

    assert (outcome, stored.version, stored.name) == ("overwritten", 2, "DEMO tickets")
    assert (stored.created_by, stored.updated_by) == ("u_alex", "u_ops")
    assert stored.config == {"jql": "project = HR"}
    assert stored.tuning == {"requests_per_minute": 600}


@pytest.mark.asyncio
async def test_put_preconditions_map_to_precondition_failed(sessions: SessionFactory) -> None:
    """A put whose version precondition does not hold is refused."""
    await _projects(sessions, ("acme", "demo"))
    repository = SqlConnectionRepository(sessions)
    created, _ = await repository.put(_connection("demo-tickets"))

    with pytest.raises(HarborPreconditionFailedError, match="version does not match"):
        await repository.put(created, expected_version=7)
    with pytest.raises(HarborPreconditionFailedError, match="already exists"):
        await repository.put(created, create_only=True)
    with pytest.raises(HarborPreconditionFailedError, match="does not exist"):
        await repository.put(_connection("missing"), expected_version=1)


@pytest.mark.asyncio
async def test_concurrent_overwrites_at_one_version_let_exactly_one_win(
    sessions: SessionFactory,
) -> None:
    """Two overwrites that expect the same version cannot both succeed."""
    await _projects(sessions, ("acme", "demo"))
    repository = SqlConnectionRepository(sessions)
    created, _ = await repository.put(_connection("demo-tickets"))
    writers = [
        ConnectionBuilder.from_existing(created).name(f"writer {index}").build()
        for index in range(2)
    ]

    results = await asyncio.gather(
        *(repository.put(writer, expected_version=1) for writer in writers),
        return_exceptions=True,
    )

    assert sum(isinstance(result, HarborPreconditionFailedError) for result in results) == 1
    final = await repository.get(tenant_id="acme", project_id="demo", connection_id="demo-tickets")
    assert final is not None and final.version == 2


@pytest.mark.asyncio
async def test_source_key_is_unique_per_tenant(sessions: SessionFactory) -> None:
    """Two connections of one tenant cannot share a source key."""
    await _projects(sessions, ("acme", "demo"), ("acme", "hr"))
    repository = SqlConnectionRepository(sessions)
    await repository.put(_connection("tickets"))
    clash = (
        ConnectionBuilder.for_new(tenant_id="acme", project_id="hr", connection_id="other")
        .source_type("jira")
        .source_key("demo/tickets")
        .build()
    )

    with pytest.raises(HarborConflictError):
        await repository.put(clash)


@pytest.mark.asyncio
async def test_list_pages_attention_first_and_filters(sessions: SessionFactory) -> None:
    """A list starts with the connections needing attention, pages and filters."""
    await _projects(sessions, ("acme", "a"), ("acme", "b"), ("other", "z"))
    repository = SqlConnectionRepository(sessions)
    for project_id, connection_id in [("b", "one"), ("a", "two"), ("a", "one")]:
        await repository.put(_connection(connection_id, project_id=project_id))
    await repository.put(_connection("hidden", project_id="z", tenant_id="other"))
    await repository.set_status(
        tenant_id="acme", source_key="b/one", status="needs_reauth", detail={"code": "401"}
    )
    scope = frozenset({"acme"})

    first, cursor = await repository.list(tenant_ids=scope, limit=2)
    second, last = await repository.list(tenant_ids=scope, limit=2, cursor=cursor)

    assert [c.ref for c in first] == ["b/one", "a/one"]
    assert [c.ref for c in second] == ["a/two"]
    assert last is None
    assert first[0].status_detail == {"code": "401"} and first[0].version == 1
    filtered, _ = await repository.list(tenant_ids=scope, status="needs_reauth")
    assert [c.ref for c in filtered] == ["b/one"]
    by_project, _ = await repository.list(tenant_ids=scope, project_id="a")
    assert [c.ref for c in by_project] == ["a/one", "a/two"]
    with pytest.raises(HarborValidationError):
        await repository.list(tenant_ids=scope, cursor="garbage")


@pytest.mark.asyncio
async def test_list_filters_by_the_deleting_status(sessions: SessionFactory) -> None:
    """A list by the deleting status returns only connections being removed."""
    await _projects(sessions, ("acme", "demo"))
    repository = SqlConnectionRepository(sessions)
    for connection_id in ("kept", "leaving"):
        await repository.put(_connection(connection_id))
    await repository.set_status(tenant_id="acme", source_key="demo/leaving", status="deleting")

    deleting, _ = await repository.list(tenant_ids=frozenset({"acme"}), status="deleting")

    assert [(c.ref, c.status) for c in deleting] == [("demo/leaving", "deleting")]


async def _schedule(
    sessions: SessionFactory, schedule_id: str, connection_ref: str, *, tenant_id: str = "acme"
) -> None:
    project_id, _, connection_id = connection_ref.partition("/")
    await SqlScheduleRepository(sessions).put(
        Schedule(
            tenant_id=tenant_id,
            schedule_id=schedule_id,
            project_id=project_id,
            connection_id=connection_id,
            interval_seconds=3600,
        ),
        expected_version=None,
        create_only=True,
    )


@pytest.mark.asyncio
async def test_list_keeps_connections_with_an_active_schedule_only_when_asked(
    sessions: SessionFactory,
) -> None:
    """The scheduled filter keeps connections with a schedule that is not paused."""
    await _projects(sessions, ("acme", "demo"))
    repository = SqlConnectionRepository(sessions)
    for connection_id in ("hourly", "nightly", "paused", "unscheduled", "theirs"):
        await repository.put(_connection(connection_id))
    await _schedule(sessions, "hourly", "demo/hourly")
    await _schedule(sessions, "nightly-a", "demo/nightly")
    await _schedule(sessions, "nightly-b", "demo/nightly")
    await _schedule(sessions, "paused", "demo/paused")
    await SqlScheduleRepository(sessions).set_paused(
        tenant_id="acme",
        schedule_id="paused",
        paused=SchedulePause(reason="maintenance window", by="u_alex", at=datetime.now(UTC)),
        actor="u_alex",
    )
    await _schedule(sessions, "theirs", "demo/theirs", tenant_id="other")
    scope = frozenset({"acme"})

    scheduled, _ = await repository.list(tenant_ids=scope, scheduled=True)
    unscheduled, _ = await repository.list(tenant_ids=scope, scheduled=False)
    first, cursor = await repository.list(tenant_ids=scope, scheduled=True, limit=1)
    second, last = await repository.list(tenant_ids=scope, scheduled=True, limit=1, cursor=cursor)

    assert [c.ref for c in scheduled] == ["demo/hourly", "demo/nightly"]
    assert [c.ref for c in unscheduled] == ["demo/paused", "demo/theirs", "demo/unscheduled"]
    assert ([c.ref for c in first], [c.ref for c in second]) == (["demo/hourly"], ["demo/nightly"])
    assert last is None


@pytest.mark.asyncio
async def test_scoped_reads_hide_other_tenants_and_delete_is_idempotent(
    sessions: SessionFactory,
) -> None:
    """A scoped read hides another tenant's row, and a row can be deleted twice."""
    await _projects(sessions, ("acme", "demo"), ("other", "z"))
    repository = SqlConnectionRepository(sessions)
    theirs, _ = await repository.put(_connection("theirs", project_id="z", tenant_id="other"))

    assert await repository.get_by_id(theirs.id, tenant_ids=frozenset({"acme"})) is None
    assert await repository.get(tenant_id="acme", project_id="z", connection_id="theirs") is None
    await repository.delete(tenant_id="other", project_id="z", connection_id="theirs")
    await repository.delete(tenant_id="other", project_id="z", connection_id="theirs")
    assert await repository.get_by_id(theirs.id, tenant_ids=None) is None


@pytest.mark.asyncio
async def test_set_status_honours_its_from_status_guard(sessions: SessionFactory) -> None:
    """A status change with a guard applies only from one of the named statuses."""
    await _projects(sessions, ("acme", "demo"))
    repository = SqlConnectionRepository(sessions)
    created, _ = await repository.put(_connection("tickets"))
    assert await repository.set_status(
        tenant_id=created.tenant_id, source_key=created.source_key, status="error"
    )
    assert (
        await repository.set_status(
            tenant_id=created.tenant_id,
            source_key=created.source_key,
            status="active",
            only_from=frozenset({"needs_reauth"}),
        )
        is False
    )
    assert await repository.set_status(
        tenant_id=created.tenant_id,
        source_key=created.source_key,
        status="active",
        only_from=frozenset({"error"}),
    )
    stored = await repository.get_by_source_key(
        tenant_id=created.tenant_id, source_key=created.source_key
    )
    assert stored is not None and stored.status == "active" and stored.version == 1


@pytest.mark.asyncio
async def test_revisions_are_saved_once_per_fingerprint_and_listed_per_connection(
    sessions: SessionFactory,
) -> None:
    """A snapshot is stored once, read within its tenant and listed oldest first."""
    revisions = SqlConnectionRevisionRepository(sessions)
    first = ConnectionSnapshot(
        tenant_id="acme",
        source_key="demo/tickets",
        source_type="jira",
        credentials={"api_token": {"secret_ref": "secret://db/a", "last4": "9f2c"}},
        config={"jql": "project = DEMO"},
    )
    second = ConnectionSnapshot(
        tenant_id="acme", source_key="demo/tickets", source_type="jira", config={"jql": "x"}
    )

    await revisions.save(first)
    await revisions.save(first)
    await revisions.save(second)

    assert await revisions.get(tenant_id="acme", fingerprint=first.fingerprint) == first
    assert await revisions.get(tenant_id="other", fingerprint=first.fingerprint) is None
    listed = await revisions.list_for_source(tenant_id="acme", source_key="demo/tickets")
    assert [snapshot.fingerprint for snapshot in listed] == [first.fingerprint, second.fingerprint]
    assert listed[0].secret_refs == ["secret://db/a"]


@pytest.mark.asyncio
async def test_revisions_are_deleted_for_one_connection_of_one_tenant(
    sessions: SessionFactory,
) -> None:
    """Every revision of the connection goes; the same key in another tenant stays.

    Mutants killed: the tenant or the source key left out of the delete; a second delete
    that fails because nothing is left.
    """
    revisions = SqlConnectionRevisionRepository(sessions)
    for tenant_id, source_key in (
        ("acme", "demo/tickets"),
        ("acme", "demo/wiki"),
        ("other", "demo/tickets"),
    ):
        for jql in ("x", "y"):
            await revisions.save(
                ConnectionSnapshot(
                    tenant_id=tenant_id,
                    source_key=source_key,
                    source_type="jira",
                    config={"jql": jql},
                )
            )

    await revisions.delete_for_source(tenant_id="acme", source_key="demo/tickets")
    await revisions.delete_for_source(tenant_id="acme", source_key="demo/tickets")

    assert await revisions.list_for_source(tenant_id="acme", source_key="demo/tickets") == []
    assert len(await revisions.list_for_source(tenant_id="acme", source_key="demo/wiki")) == 2
    assert len(await revisions.list_for_source(tenant_id="other", source_key="demo/tickets")) == 2


_LEGACY_ROWS = [
    ("s1", "acme", "demo", "jira_cloud", "DEMO Tickets", "active"),
    ("s2", "acme", "demo", "jira", "DEMO tickets", "paused"),
    ("s3", "acme", "hr", "local", "DEMO Tickets", "active"),
    ("s4", "acme", "demo", "notion", "Wiki", "active"),
]


def _seed_legacy_sources(database: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{database}")
    with engine.begin() as connection:
        for project_id in ("demo", "hr"):
            connection.execute(
                sa.text(
                    "INSERT INTO projects (id, tenant_id, name, description, collection, status,"
                    " created_at, updated_at, documents, chunks, size_bytes)"
                    " VALUES (:id, 'acme', :id, '', :id, 'active', '2026-01-01', '2026-01-01',"
                    " 0, 0, 0)"
                ),
                {"id": project_id},
            )
        for source_id, tenant_id, project_id, source_type, name, status in _LEGACY_ROWS:
            connection.execute(
                sa.text(
                    "INSERT INTO sources (id, tenant_id, project_id, source_type, name,"
                    " config_json, secret_refs, status, documents, chunks, errors)"
                    " VALUES (:id, :tenant, :project, :type, :name, :config, '[]', :status,"
                    " 0, 0, 0)"
                ),
                {
                    "id": source_id,
                    "tenant": tenant_id,
                    "project": project_id,
                    "type": source_type,
                    "name": name,
                    "status": status,
                    "config": (
                        '{"base_url": "https://acme.atlassian.net", "token": {"secret_ref":'
                        ' "secret://db/t"}, "project_keys": ["DEMO"], "page_size": 50}'
                    ),
                },
            )
    engine.dispose()


def _rows(database: Path) -> dict[str, dict[str, object]]:
    engine = sa.create_engine(f"sqlite:///{database}")
    try:
        with engine.connect() as connection:
            result = connection.execute(sa.text("SELECT * FROM sources ORDER BY id")).mappings()
            return {str(row["id"]): dict(row) for row in result}
    finally:
        engine.dispose()


def test_0041_backfills_unique_connection_ids_and_splits_legacy_config(tmp_path: Path) -> None:
    """Migration 0041 gives old rows unique connection IDs and splits their config."""
    database = tmp_path / "control.db"
    dsn = f"sqlite+aiosqlite:///{database}"
    config = _build_config(dsn)
    command.upgrade(config, "0040")
    _seed_legacy_sources(database)

    run_migrations(dsn)
    rows = _rows(database)

    assert [rows[key]["connection_id"] for key in ("s1", "s2", "s3")] == [
        "demo-tickets",
        "demo-tickets-2",
        "demo-tickets",
    ]
    assert rows["s1"]["source_key"] == "demo/demo-tickets"
    assert rows["s3"]["source_key"] == "hr/demo-tickets"
    assert rows["s1"]["source_type"] == "jira" and rows["s3"]["source_type"] == "local_file"
    assert rows["s2"]["status"] == "active" and rows["s2"]["version"] == 1
    assert '"api_token": {"secret_ref": "secret://db/t"}' in str(rows["s1"]["credentials"])
    assert '"method": "pat"' in str(rows["s1"]["credentials"])
    assert '"project_keys": ["DEMO"]' in str(rows["s1"]["config_json"])
    assert '"page_size": 50' in str(rows["s1"]["tuning"])
    assert rows["s4"]["status"] == "error" and "unknown source type" in str(
        rows["s4"]["status_detail"]
    )

    command.downgrade(config, "0040")
    restored = _rows(database)
    assert restored["s1"]["source_type"] == "jira"
    assert restored["s3"]["source_type"] == "local"
    assert '"token": {"secret_ref": "secret://db/t"}' in str(restored["s1"]["config_json"])
    assert '"page_size": 50' in str(restored["s1"]["config_json"])
    assert "connection_id" not in restored["s1"]
    assert "method" not in str(restored["s1"]["config_json"])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["deleting", "needs_reauth"])
async def test_refresh_rejects_a_concurrent_status_change(
    sessions: SessionFactory, status: ConnectionStatus
) -> None:
    await _projects(sessions, ("acme", "demo"))
    repository = SqlConnectionRepository(sessions)
    original, _ = await repository.put(_connection("tickets"))
    detail = {"job_id": "job-1", "purge": True} if status == "deleting" else {"reason": "expired"}
    await repository.set_status(
        tenant_id="acme", source_key=original.source_key, status=status, detail=detail
    )
    with pytest.raises(HarborPreconditionFailedError):
        await repository.put(
            original, expected_version=original.version, expected_status=original.status
        )
    saved = await repository.get_by_id(original.id, tenant_ids=None)
    assert saved is not None
    assert (saved.status, saved.status_detail, saved.version) == (status, detail, original.version)


@pytest.mark.asyncio
async def test_refresh_keeps_latest_detail_when_status_is_unchanged(
    sessions: SessionFactory,
) -> None:
    await _projects(sessions, ("acme", "demo"))
    repository = SqlConnectionRepository(sessions)
    original, _ = await repository.put(
        ConnectionBuilder.from_existing(_connection("tickets"))
        .status("needs_reauth", {"reason": "expired"})
        .build()
    )
    await repository.set_status(
        tenant_id="acme",
        source_key=original.source_key,
        status="needs_reauth",
        detail={"reason": "revoked"},
    )
    changed = ConnectionBuilder.from_existing(original).config({"project_keys": ["ENG"]}).build()
    saved, _ = await repository.put(
        changed, expected_version=original.version, expected_status=original.status
    )
    assert saved.config == changed.config
    assert saved.status_detail == {"reason": "revoked"}


@pytest.mark.asyncio
async def test_refresh_cannot_overwrite_a_recreated_connection(sessions: SessionFactory) -> None:
    await _projects(sessions, ("acme", "demo"))
    repository = SqlConnectionRepository(sessions)
    original, _ = await repository.put(_connection("tickets"))
    await repository.delete(tenant_id="acme", project_id="demo", connection_id="tickets")
    replacement, _ = await repository.put(_connection("tickets"))
    assert original.id != replacement.id
    with pytest.raises(HarborPreconditionFailedError):
        await repository.put(
            original, expected_version=original.version, expected_status=original.status
        )
    assert await repository.get_by_id(replacement.id, tenant_ids=None) == replacement
