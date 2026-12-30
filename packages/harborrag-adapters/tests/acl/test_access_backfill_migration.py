"""Migration 0054 fills tenants and labels each existing document with its own source."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine.interfaces import DBAPICursor
from sqlalchemy.exc import IntegrityError

from harborrag_adapters.repositories.database.control_plane.migrations import _build_config
from harborrag_adapters.repositories.database.ingestion_control.schema import DOCUMENTS
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import (
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    canary_project_id,
    canary_source_id,
)

from .conftest import SCHEMA_BACKENDS
from .sync_database import SyncDatabase
from .test_access_schema import NOW, _row

pytestmark = [
    pytest.mark.acl,
    pytest.mark.filterwarnings(
        "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
    ),
]

REVISION = "0054"
PREVIOUS_REVISION = "0053"
MIGRATION_LOGGER = "harborrag.migrations.0054"
LABELS_CHECK = "ck_documents_labels_complete"
SOURCE_CHECK = "ck_documents_source_names_project"
"""0052's check on documents, which 0054 replaces and its downgrade restores."""


class _Source(NamedTuple):
    """A sources row to seed.

    Attributes:
        source_id: Value of ``sources.id``, the label a document takes.
        tenant_id: Tenant of the source and of its project.
        project_id: Project the source sits in.
        source_key: Value a document's ``connection_id`` holds for this source.
        status: Connection status; ``deleted`` for a connection deleted without purge.
    """

    source_id: str
    tenant_id: str
    project_id: str
    source_key: str
    status: str = "active"


class _Document(NamedTuple):
    """A documents row to seed.

    Attributes:
        document_id: Zero-padded, so keyset pages follow the numbering.
        tenant_id: Tenant of the document.
        connection_id: Source key the document was ingested under.
    """

    document_id: str
    tenant_id: str
    connection_id: str


def _canary_source(
    key: str, project_key: str, tenant_id: str, *, status: str = "active"
) -> _Source:
    """Return a canary source whose source key differs from its connection ID."""
    project_id = canary_project_id(project_key)
    return _Source(canary_source_id(key), tenant_id, project_id, f"{project_id}/{key}", status)


EMPLOYEES = _canary_source("employees", PROJECT_A, TENANT_A)
RECRUITING = _canary_source("recruiting", PROJECT_A, TENANT_A)
ARCH = _canary_source("arch", PROJECT_INTERNAL, TENANT_A)
RETIRED = _canary_source("tech", PROJECT_A, TENANT_A, status="deleted")
TENANTB = _canary_source("tenantb", PROJECT_B, TENANT_B)


_Migrated = tuple[SyncDatabase, Config]
"""A database at 0053 and the Alembic config that migrates it."""


def _insert(database: SyncDatabase, table_name: str, rows: Sequence[Mapping[str, object]]) -> None:
    """Insert ``rows``, with placeholders in the required columns each row leaves out."""
    table = database.reflect([table_name]).tables[table_name]
    for row in rows:
        database.execute(sa.insert(table).values(**_row(table, **row)))


def _query(database: SyncDatabase, statement: str) -> list[tuple[object, ...]]:
    """Return the rows ``statement`` selects."""
    return database.execute(statement)


def _execute(database: SyncDatabase, statement: str) -> None:
    """Run one statement and commit it."""
    database.execute(statement)


def _sqlite_at_previous_revision(tmp_path: Path) -> _Migrated:
    """Migrate a new SQLite file to 0053 and return it with its Alembic config."""
    url = sa.make_url(f"sqlite+aiosqlite:///{tmp_path / 'control.db'}")
    return _at_previous_revision(url)


def _at_previous_revision(url: sa.URL) -> _Migrated:
    """Migrate the database at ``url`` to 0053 and return it with its Alembic config."""
    database = SyncDatabase(url)
    config = _build_config(database.dsn)
    command.upgrade(config, PREVIOUS_REVISION)
    return database, config


@pytest.fixture
def previous_sqlite(tmp_path: Path) -> Iterator[_Migrated]:
    """Yield a SQLite database at 0053 with its Alembic config."""
    database, config = _sqlite_at_previous_revision(tmp_path)
    try:
        yield database, config
    finally:
        database.close()


@pytest.fixture(params=SCHEMA_BACKENDS)
def previous_database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Migrated]:
    """Yield a SQLite or a PostgreSQL database at 0053 with its Alembic config.

    The PostgreSQL database is a new empty one, migrated from nothing, because the
    shared template already sits at head.
    """
    if request.param == "sqlite":
        database, config = _sqlite_at_previous_revision(tmp_path)
    else:
        database, config = _at_previous_revision(request.getfixturevalue("empty_database_url"))
    try:
        yield database, config
    finally:
        database.close()


def _seed_sources(database: SyncDatabase, *sources: _Source) -> None:
    """Insert the sources and the projects they sit in."""
    projects = sorted({(source.project_id, source.tenant_id) for source in sources})
    _insert(
        database, "projects", [{"id": project, "tenant_id": tenant} for project, tenant in projects]
    )
    _insert(
        database,
        "sources",
        [
            {
                "id": source.source_id,
                "tenant_id": source.tenant_id,
                "project_id": source.project_id,
                "connection_id": source.source_id,
                "source_key": source.source_key,
                "status": source.status,
            }
            for source in sources
        ],
    )


def _seed_documents(database: SyncDatabase, documents: Sequence[_Document]) -> None:
    """Insert the documents, each with one active version."""
    _insert(
        database,
        "documents",
        [
            {
                "document_id": document.document_id,
                "tenant_id": document.tenant_id,
                "connection_id": document.connection_id,
                "source_item_id": document.document_id,
            }
            for document in documents
        ],
    )
    _insert(
        database,
        "document_versions",
        [
            {
                "document_version_id": f"ver_{document.document_id}",
                "document_id": document.document_id,
                "status": "ACTIVE",
            }
            for document in documents
        ],
    )


def _documents_of(sources: Sequence[_Source], *, per_source: int) -> list[_Document]:
    """Return ``per_source`` documents ingested under each source, numbered from 1."""
    return [
        _Document(f"doc_{number:02d}", source.tenant_id, source.source_key)
        for number, source in enumerate(
            (source for source in sources for _ in range(per_source)), start=1
        )
    ]


def _labels(database: SyncDatabase) -> dict[str, tuple[object, object]]:
    """Return each document's ``(project_id, source_id)``."""
    rows = _query(database, "SELECT document_id, project_id, source_id FROM documents")
    return {
        str(document_id): (project_id, source_id) for document_id, project_id, source_id in rows
    }


def _expected_labels(documents: Sequence[_Document], source: _Source) -> dict[str, tuple[str, str]]:
    """Return the labels ``source`` gives each of ``documents``."""
    return {document.document_id: (source.project_id, source.source_id) for document in documents}


def _revision(database: SyncDatabase) -> object:
    """Return the revision the database is stamped at."""
    ((version,),) = _query(database, "SELECT version_num FROM alembic_version")
    return version


def _document_checks(database: SyncDatabase) -> list[str | None]:
    """Return the names of the checks on documents in order, one entry per check."""
    checks = database.inspect(lambda inspector: inspector.get_check_constraints("documents"))
    return sorted((check["name"] for check in checks), key=str)


@contextmanager
def _document_updates() -> Iterator[list[int]]:
    """Record the row count of every UPDATE of documents that any engine runs meanwhile."""
    rowcounts: list[int] = []

    def record(connection: sa.Connection, cursor: DBAPICursor, statement: str, *_: object) -> None:
        del connection
        if statement.lstrip().startswith("UPDATE documents"):
            rowcounts.append(cursor.rowcount)

    sa.event.listen(sa.Engine, "after_cursor_execute", record)
    try:
        yield rowcounts
    finally:
        sa.event.remove(sa.Engine, "after_cursor_execute", record)


def _row_ids(database: SyncDatabase) -> dict[str, list[object]]:
    """Return the IDs of the projects, sources, documents and versions, each in order."""
    return {
        table: [row[0] for row in database.execute(f"SELECT {column} FROM {table} ORDER BY 1")]
        for table, column in (
            ("projects", "id"),
            ("sources", "id"),
            ("documents", "document_id"),
            ("document_versions", "document_version_id"),
        )
    }


def _seed_access_rows(database: SyncDatabase) -> None:
    """Add a group, a user and a tenant grant to the tenant that 0054 filled."""
    _insert(database, "acl_groups", [{"group_id": "grp_hr", "tenant_id": TENANT_A, "name": "HR"}])
    _insert(
        database,
        "acl_users",
        [{"user_id": "usr_hr", "tenant_id": TENANT_A, "email": "hr.user@example.com"}],
    )
    _insert(
        database,
        "acl_grants",
        [{"grant_id": "gnt_hr", "group_id": "grp_hr", "tenant_id": TENANT_A, "role": "reader"}],
    )


def _access_row_counts(database: SyncDatabase) -> list[object]:
    """Return how many groups, users and grants the database holds."""
    return list(
        database.execute(
            "SELECT (SELECT count(*) FROM acl_groups), (SELECT count(*) FROM acl_users), "
            "(SELECT count(*) FROM acl_grants)"
        )[0]
    )


def test_populated_database_upgrade_downgrade_upgrade(previous_database: _Migrated) -> None:
    """No row is lost across upgrade, downgrade and upgrade, and labels come back.

    The database holds mapped documents, those of a connection deleted without purge and
    two unmapped ones. Going down to 0053 only clears labels. Going down to 0051 also
    drops the access tables and deletes the deleted source, because code at 0051 would
    list it as live, so its documents stay but lose their label. The last upgrade ends at
    head with no difference between the models and the schema.

    Kills the mutants: ``sources.connection_id`` matched instead of ``sources.source_key``
    (here the two differ), a 0054 that keeps 0052's check, a 0054 downgrade that leaves
    labels or does not restore 0052's check, a 0052 downgrade that deletes documents, and
    a head that drifts from the models (``alembic check``).
    """
    database, config = previous_database
    sources = (EMPLOYEES, RECRUITING, ARCH, TENANTB, RETIRED)
    mapped = _documents_of(sources, per_source=3)
    unmapped = [
        _Document("doc_16", TENANT_A, "retired-before-0041"),
        _Document("doc_17", TENANT_B, "retired-before-0041"),
    ]
    _seed_sources(database, *sources)
    _seed_documents(database, [*mapped, *unmapped])
    rows_before = _row_ids(database)
    unlabelled = {document.document_id: (None, None) for document in unmapped}
    expected: dict[str, tuple[object, object]] = dict(unlabelled)
    for index, source in enumerate(sources):
        expected |= _expected_labels(mapped[3 * index : 3 * index + 3], source)
    expected_after_0051 = {
        **expected,
        **{document.document_id: (None, None) for document in mapped[12:]},
    }

    command.upgrade(config, "head")
    after_upgrade = (_row_ids(database), _labels(database), _document_checks(database))
    _seed_access_rows(database)
    command.downgrade(config, PREVIOUS_REVISION)
    after_one_step_down = (
        _row_ids(database),
        _labels(database),
        _access_row_counts(database),
        _document_checks(database),
    )
    command.upgrade(config, "head")
    after_reupgrade = (
        _row_ids(database),
        _labels(database),
        _access_row_counts(database),
        _document_checks(database),
    )
    command.downgrade(config, "0051")
    after_full_downgrade = _row_ids(database)
    tables_at_0051 = database.inspect(lambda inspector: set(inspector.get_table_names()))
    command.upgrade(config, "head")
    final = (_row_ids(database), _labels(database))
    command.check(config)

    sources_without_retired = [row for row in rows_before["sources"] if row != RETIRED.source_id]
    assert [len(ids) for ids in rows_before.values()] == [3, 5, 17, 17]
    assert after_upgrade == (rows_before, expected, [LABELS_CHECK])
    assert after_one_step_down == (
        rows_before,
        dict.fromkeys(expected, (None, None)),
        [1, 1, 1],
        [SOURCE_CHECK],
    )
    assert after_reupgrade == (rows_before, expected, [1, 1, 1], [LABELS_CHECK])
    assert after_full_downgrade == {**rows_before, "sources": sources_without_retired}
    assert not {name for name in tables_at_0051 if name.startswith("acl_")} | (
        tables_at_0051 & {"tenants"}
    )
    assert final == (
        {**rows_before, "sources": sources_without_retired},
        expected_after_0051,
    )
    assert _revision(database) == ScriptDirectory.from_config(config).get_current_head()
    assert _query(
        database,
        "SELECT count(*) FROM documents WHERE (project_id IS NULL) <> (source_id IS NULL)",
    ) == [(0,)]


@pytest.mark.unit
@pytest.mark.timeout(60)
def test_backfill_spans_several_batches(previous_sqlite: _Migrated, small_batches: None) -> None:
    """Thirteen documents take three committed pages of five, past an unmapped one.

    Kills the mutant ``LIMIT`` without paging by key, which loops forever (the
    timeout) or stops after the first page.
    """
    del small_batches
    database, config = previous_sqlite
    mapped = _documents_of((EMPLOYEES,), per_source=13)
    unmapped = mapped.pop(5)._replace(connection_id="retired-before-0041")
    _seed_sources(database, EMPLOYEES)
    _seed_documents(database, [*mapped, unmapped])

    with _document_updates() as rowcounts:
        command.upgrade(config, "head")

    assert _labels(database) == {
        **_expected_labels(mapped, EMPLOYEES),
        unmapped.document_id: (None, None),
    }
    assert rowcounts == [5, 4, 3]


@pytest.mark.unit
def test_unmapped_documents_are_counted_not_guessed(
    previous_sqlite: _Migrated, caplog: pytest.LogCaptureFixture
) -> None:
    """Two TENANT-B documents name a TENANT_A source key; they stay unlabelled and are counted.

    The console prints only the message, so the IDs and the count must be in it. Kills
    the mutants that match on ``connection_id`` alone across tenants, that log one
    record per document, and that keep the IDs and count only in the record's extras.
    """
    database, config = previous_sqlite
    labelled = [
        _Document("doc_01", TENANT_A, EMPLOYEES.source_key),
        _Document("doc_02", TENANT_B, TENANTB.source_key),
    ]
    unmapped = [
        _Document("doc_03", TENANT_B, EMPLOYEES.source_key),
        _Document("doc_04", TENANT_B, EMPLOYEES.source_key),
    ]
    _seed_sources(database, EMPLOYEES, TENANTB)
    _seed_documents(database, [*labelled, *unmapped])

    with caplog.at_level(logging.INFO, logger=MIGRATION_LOGGER):
        command.upgrade(config, "head")

    records = [record for record in caplog.records if record.name == MIGRATION_LOGGER]
    assert _labels(database) == {
        **_expected_labels(labelled[:1], EMPLOYEES),
        **_expected_labels(labelled[1:], TENANTB),
        **{document.document_id: (None, None) for document in unmapped},
    }
    fields = ("levelno", "tenant_id", "connection_id", "documents_count")
    assert [tuple(vars(record)[field] for field in fields) for record in records] == [
        (logging.INFO, TENANT_B, EMPLOYEES.source_key, 2)
    ]
    assert records[0].getMessage() == (
        "labels_backfill.unmapped_documents "
        f"tenant_id={TENANT_B} connection_id={EMPLOYEES.source_key} documents_count=2"
    )
    logged = repr(vars(records[0]))
    assert not [document.document_id for document in unmapped if document.document_id in logged]


@pytest.mark.unit
def test_same_source_key_in_two_tenants_maps_each_to_its_own_source(
    previous_sqlite: _Migrated,
) -> None:
    """Kills the mutant that joins the source without ``tenant_id``."""
    database, config = previous_sqlite
    tenant_a_source = _Source(
        "src_shared_tenant_a", TENANT_A, canary_project_id(PROJECT_A), "shared"
    )
    tenant_b_source = _Source("src_shared_b", TENANT_B, canary_project_id(PROJECT_B), "shared")
    tenant_a_document = _Document("doc_01", TENANT_A, "shared")
    tenant_b_document = _Document("doc_02", TENANT_B, "shared")
    _seed_sources(database, tenant_a_source, tenant_b_source)
    _seed_documents(database, [tenant_a_document, tenant_b_document])

    command.upgrade(config, "head")

    assert _labels(database) == {
        **_expected_labels([tenant_a_document], tenant_a_source),
        **_expected_labels([tenant_b_document], tenant_b_source),
    }


@pytest.mark.unit
def test_documents_of_deleted_connections_are_labelled(previous_sqlite: _Migrated) -> None:
    """A connection deleted without purge keeps its source row, so its documents map to it.

    Kills the mutant that matches only sources whose status is not ``deleted``.
    """
    database, config = previous_sqlite
    retired = _canary_source("recruiting", PROJECT_A, TENANT_A, status="deleted")
    live_document = _Document("doc_01", TENANT_A, EMPLOYEES.source_key)
    retired_document = _Document("doc_02", TENANT_A, retired.source_key)
    _seed_sources(database, EMPLOYEES, retired)
    _seed_documents(database, [live_document, retired_document])

    command.upgrade(config, "head")

    assert _labels(database) == {
        **_expected_labels([live_document], EMPLOYEES),
        **_expected_labels([retired_document], retired),
    }


def test_project_label_without_a_source_is_relabelled_or_cleared(
    previous_database: _Migrated,
) -> None:
    """A project label held without a source takes its source's labels, or is cleared.

    0052's check accepts such a row and the labels check refuses it, so a row the walk
    skips would fail the upgrade on every run. Here the mapped document holds the wrong
    project. Kills the mutant that updates only documents whose source exists.
    """
    database, config = previous_database
    mapped = _Document("doc_01", TENANT_A, EMPLOYEES.source_key)
    unmapped = _Document("doc_02", TENANT_A, "retired-before-0041")
    _seed_sources(database, EMPLOYEES, ARCH)
    _seed_documents(database, [mapped, unmapped])
    _execute(database, f"UPDATE documents SET project_id = '{ARCH.project_id}'")

    command.upgrade(config, REVISION)

    assert _labels(database) == {
        **_expected_labels([mapped], EMPLOYEES),
        unmapped.document_id: (None, None),
    }
    assert _revision(database) == REVISION


@pytest.mark.unit
def test_backfill_rerun_is_noop(previous_sqlite: _Migrated) -> None:
    """A second run of 0054 changes no row and adds no tenant or check.

    Kills the mutants: the UPDATE without ``source_id IS NULL``, which rewrites every
    labelled row, and the tenants fill without ``NOT EXISTS``.
    """
    database, config = previous_sqlite
    documents = [
        *_documents_of((EMPLOYEES, TENANTB), per_source=2),
        _Document("doc_05", TENANT_A, "retired-before-0041"),
    ]
    _seed_sources(database, EMPLOYEES, TENANTB)
    _seed_documents(database, documents)
    command.upgrade(config, REVISION)
    labels_before = _labels(database)
    tenants_before = _query(database, "SELECT * FROM tenants ORDER BY tenant_id")

    _execute(database, "UPDATE alembic_version SET version_num = '0053'")
    with _document_updates() as rowcounts:
        command.upgrade(config, REVISION)

    assert _labels(database) == labels_before
    assert [label for label in labels_before.values() if label != (None, None)]
    assert _query(database, "SELECT * FROM tenants ORDER BY tenant_id") == tenants_before
    assert rowcounts == [0]
    assert _document_checks(database) == [LABELS_CHECK]
    assert _revision(database) == REVISION


@pytest.mark.unit
def test_tenants_filled_from_every_tenant_bearing_table_without_wildcard(
    previous_sqlite: _Migrated,
) -> None:
    """Each tenant-bearing table adds its own tenant; ``*`` and existing rows add nothing.

    The source sits in a project of another tenant, as a legacy row that 0052's NOT
    VALID key leaves in place can, so only the sources arm names its tenant.

    Kills the mutants: any one of the five tables left out of the union, the
    ``<> '*'`` filter dropped, and ``NOT EXISTS`` dropped.
    """
    database, config = previous_sqlite
    key = generate_key("dev")
    _insert(database, "tenants", [{"tenant_id": "CANARY-PRESENT", "created_at": NOW}])
    _insert(
        database,
        "projects",
        [
            {"id": "prj_projects", "tenant_id": "CANARY-PROJECTS"},
            {"id": "prj_present", "tenant_id": "CANARY-PRESENT"},
            {"id": "prj_wildcard", "tenant_id": "*"},
        ],
    )
    _insert(
        database,
        "sources",
        [{"id": "src_sources", "tenant_id": "CANARY-SOURCES", "project_id": "prj_projects"}],
    )
    _insert(
        database,
        "source_scopes",
        [
            {"source_scope_id": "scope_scopes", "tenant_id": "CANARY-SCOPES"},
            {"source_scope_id": "scope_wildcard", "tenant_id": "*"},
        ],
    )
    _insert(
        database,
        "documents",
        [
            {"document_id": "doc_01", "tenant_id": "CANARY-DOCUMENTS", "source_item_id": "1"},
            {"document_id": "doc_02", "tenant_id": "*", "source_item_id": "2"},
        ],
    )
    _insert(
        database,
        "mcp_api_keys",
        [
            {
                "key_id": key.key_id,
                "tenant_id": "CANARY-KEYS",
                "secret_hash": key.secret_hash,
                "environment": "dev",
                "created_at": NOW,
                "expires_at": NOW + timedelta(days=7),
            }
        ],
    )

    command.upgrade(config, "head")

    assert _query(database, "SELECT tenant_id FROM tenants ORDER BY tenant_id") == [
        ("CANARY-DOCUMENTS",),
        ("CANARY-KEYS",),
        ("CANARY-PRESENT",),
        ("CANARY-PROJECTS",),
        ("CANARY-SCOPES",),
        ("CANARY-SOURCES",),
    ]


@pytest.mark.unit
def test_interrupted_backfill_keeps_committed_batches(
    previous_sqlite: _Migrated, small_batches: None
) -> None:
    """A failure in the second page keeps the first page labelled and the revision at 0053.

    Kills the mutant that walks the pages inside the revision's transaction, which a
    failure rolls back whole.
    """
    del small_batches
    database, config = previous_sqlite
    documents = _documents_of((EMPLOYEES,), per_source=12)
    _seed_sources(database, EMPLOYEES)
    _seed_documents(database, documents)
    _execute(
        database,
        "CREATE TRIGGER interrupt_backfill BEFORE UPDATE OF source_id ON documents "
        "WHEN NEW.document_id = 'doc_07' "
        "BEGIN SELECT RAISE(ABORT, 'backfill interrupted'); END",
    )

    with pytest.raises(IntegrityError, match="backfill interrupted"):
        command.upgrade(config, REVISION)
    labelled_after_failure = sorted(
        document_id for document_id, labels in _labels(database).items() if labels != (None, None)
    )
    revision_after_failure = _revision(database)
    _execute(database, "DROP TRIGGER interrupt_backfill")
    command.upgrade(config, REVISION)

    assert labelled_after_failure == [document.document_id for document in documents[:5]]
    assert revision_after_failure == PREVIOUS_REVISION
    assert _labels(database) == _expected_labels(documents, EMPLOYEES)
    assert _revision(database) == REVISION


@pytest.mark.unit
def test_downgrade_clears_labels_in_batches_and_keeps_tenants(
    previous_sqlite: _Migrated, small_batches: None
) -> None:
    """Downgrading to 0053 clears every label page by page and swaps back to 0052's check.

    Kills the mutants: a downgrade that leaves the labels, one that keeps the labels
    check or does not restore 0052's, and one that deletes the tenants rows, which only
    0052's downgrade may drop.
    """
    del small_batches
    database, config = previous_sqlite
    documents = _documents_of((EMPLOYEES,), per_source=12)
    _seed_sources(database, EMPLOYEES)
    _seed_documents(database, documents)
    command.upgrade(config, REVISION)
    tenants_before = _query(database, "SELECT * FROM tenants")

    with _document_updates() as rowcounts:
        command.downgrade(config, PREVIOUS_REVISION)

    assert _labels(database) == {document.document_id: (None, None) for document in documents}
    assert rowcounts == [5, 5, 2]
    assert _document_checks(database) == [SOURCE_CHECK]
    assert [tenant_id for tenant_id, _created_at in tenants_before] == [TENANT_A]
    assert _query(database, "SELECT * FROM tenants") == tenants_before
    assert _revision(database) == PREVIOUS_REVISION


@pytest.mark.unit
@pytest.mark.parametrize(
    "labels",
    [
        pytest.param({"project_id": canary_project_id(PROJECT_A)}, id="project-only"),
        pytest.param({"source_id": canary_source_id("employees")}, id="source-only"),
    ],
)
def test_labels_check_refuses_a_half_labelled_document(
    migrated_sqlite: sa.Engine, labels: dict[str, object]
) -> None:
    """A document names both its project and its source, or neither.

    MATCH SIMPLE skips ``fk_documents_source_labels`` when either label is NULL, so only
    the check refuses these rows. Kills the mutants: the check missing, and a one-sided
    check that only requires a project when a source is named.
    """
    documents = sa.Table("documents", sa.MetaData(), autoload_with=migrated_sqlite)

    with pytest.raises(IntegrityError, match=LABELS_CHECK), migrated_sqlite.begin() as connection:
        connection.execute(
            sa.insert(documents).values(
                **_row(documents, document_id="doc_01", tenant_id=TENANT_A, **labels)
            )
        )


@pytest.mark.unit
def test_documents_model_declares_the_labels_check(migrated_sqlite: sa.Engine) -> None:
    """The ingestion model holds the same labels check as the migrated database.

    Alembic does not compare check constraints, so the drift test cannot see this.
    Kills the mutant that leaves the check out of the model.
    """
    declared = {
        (constraint.name, str(constraint.sqltext))
        for constraint in DOCUMENTS.constraints
        if isinstance(constraint, sa.CheckConstraint)
    }
    reflected = {
        (check["name"], check["sqltext"])
        for check in sa.inspect(migrated_sqlite).get_check_constraints("documents")
    }

    assert declared == reflected == {(LABELS_CHECK, "(project_id IS NULL) = (source_id IS NULL)")}
