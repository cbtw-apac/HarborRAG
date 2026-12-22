"""Migration 0052 makes an invalid or cross-tenant access row impossible in the database.

The row-level tests run on SQLite (``unit``) and on PostgreSQL (``integration``), so a
constraint that only one dialect enforces fails the other run.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.exc import IntegrityError, ProgrammingError

from harborrag_adapters.repositories.database.control_plane.migrations import _build_config
from harborrag_core.schemas.ids import new_grant_id, new_group_id, new_user_id
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    PROJECT_A,
    PROJECT_B,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.grants import GrantRole

from .conftest import SCHEMA_BACKENDS
from .sync_database import SyncDatabase

pytestmark = [
    pytest.mark.acl,
    pytest.mark.filterwarnings(
        "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
    ),
    # PostgreSQL reflects the NOT VALID label check with a ``not_valid`` option that
    # SQLAlchemy's CheckConstraint cannot take back; the check itself is unaffected.
    pytest.mark.filterwarnings(
        "ignore:Can't validate argument 'dialect_options':sqlalchemy.exc.SAWarning"
    ),
]

NOW = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
ACCESS_TABLES = frozenset(
    {
        "tenants",
        "acl_users",
        "acl_groups",
        "acl_group_memberships",
        "acl_grants",
        "acl_api_keys",
        "acl_audit_log",
    }
)
PARENT_UNIQUE_KEYS = frozenset({"uq_projects_id_tenant", "uq_sources_id_project_tenant"})
SQLITE_AUDIT_TRIGGERS = frozenset(
    {"trg_acl_audit_log_no_update", "trg_acl_audit_log_no_delete", "trg_acl_audit_log_no_replace"}
)
LABEL_OBJECTS = frozenset(
    {
        "fk_sources_project_tenant",
        "fk_documents_source_labels",
        "documents.project_id",
        "documents.source_id",
    }
)
DOCUMENT_INDEXES = frozenset({"ix_documents_source_scope_id", "ix_documents_tenant_id"})


def _is_generated(column: sa.Column[object]) -> bool:
    """Tell whether the database fills ``column`` when an insert leaves it out."""
    integer_key = column.primary_key and isinstance(column.type, sa.Integer)
    return column.nullable or column.server_default is not None or integer_key


def _row(table: sa.Table, **given: object) -> dict[str, object]:
    """Fill every required column of ``table`` with a placeholder, then apply ``given``."""
    row: dict[str, object] = {}
    for column in table.columns:
        if column.name in given or _is_generated(column):
            continue
        if isinstance(column.type, sa.Integer):
            row[column.name] = 0
        elif isinstance(column.type, sa.JSON):
            row[column.name] = {}
        elif isinstance(column.type, sa.DateTime):
            row[column.name] = NOW
        else:
            row[column.name] = "x"
    return {**row, **given}


class _AccessDatabase:
    """The migrated database; each write runs and commits in its own transaction.

    Args:
        database: The migrated SQLite or PostgreSQL database.
    """

    def __init__(self, database: SyncDatabase) -> None:
        self.sync = database
        self._metadata = database.reflect(
            ["projects", "sources", "documents", *sorted(ACCESS_TABLES)]
        )

    @property
    def is_postgres(self) -> bool:
        """Whether the database is PostgreSQL."""
        return self.sync.is_postgres

    def insert(self, table_name: str, **given: object) -> None:
        """Insert one row, with placeholders in the required columns ``given`` leaves out."""
        table = self._metadata.tables[table_name]
        self.sync.execute(sa.insert(table).values(**_row(table, **given)))

    def replace(self, table_name: str, **given: object) -> None:
        """Write one row with SQLite's INSERT OR REPLACE, which drops a conflicting row."""
        table = self._metadata.tables[table_name]
        self.sync.execute(sa.insert(table).prefix_with("OR REPLACE").values(**_row(table, **given)))

    def update(self, table_name: str, values: Mapping[str, object]) -> None:
        """Set ``values`` on every row of the table."""
        self.sync.execute(sa.update(self._metadata.tables[table_name]).values(**values))

    def delete(self, table_name: str, **match: object) -> None:
        """Delete the rows whose columns equal ``match``, or every row when it is empty."""
        table = self._metadata.tables[table_name]
        conditions = [table.c[name] == value for name, value in match.items()]
        self.sync.execute(sa.delete(table).where(*conditions))

    def rows(self, table_name: str) -> list[tuple[object, ...]]:
        """Return every row of the table, in primary key order."""
        table = self._metadata.tables[table_name]
        return self.sync.execute(sa.select(table).order_by(*table.primary_key.columns))

    def count(self, table_name: str) -> int:
        """Return the number of rows in the table."""
        return len(self.rows(table_name))


def _foreign_key_refusal(
    database: _AccessDatabase, constraint: str
) -> AbstractContextManager[pytest.ExceptionInfo[IntegrityError]]:
    """Expect an ``IntegrityError`` from foreign key ``constraint``.

    PostgreSQL names the constraint in its message; SQLite only says that a foreign key
    failed, so the SQLite run checks the refusal and not which key refused.
    """
    return pytest.raises(
        IntegrityError,
        match=constraint if database.is_postgres else "FOREIGN KEY constraint failed",
    )


def _seed_canary(database: _AccessDatabase) -> None:
    """Insert the canary tenants, projects and sources."""
    for tenant in CANARY_CORPUS.tenants:
        database.insert("tenants", tenant_id=tenant.tenant_id)
    for project in CANARY_CORPUS.projects:
        database.insert(
            "projects",
            id=canary_project_id(project.key),
            tenant_id=project.tenant_id,
            name=project.display_name,
        )
    for source in CANARY_CORPUS.sources:
        project = CANARY_CORPUS.project(source.project_key)
        database.insert(
            "sources",
            id=canary_source_id(source.key),
            tenant_id=project.tenant_id,
            project_id=canary_project_id(project.key),
            connection_id=source.key,
            source_key=source.key,
            name=source.key,
        )


def _add_user(database: _AccessDatabase, tenant_id: str, *, email: str | None = None) -> str:
    """Insert a user of ``tenant_id`` and return its ID."""
    user_id = new_user_id()
    database.insert(
        "acl_users",
        user_id=user_id,
        tenant_id=tenant_id,
        email=email or f"{user_id}@example.com",
    )
    return user_id


def _add_group(database: _AccessDatabase, tenant_id: str, *, name: str | None = None) -> str:
    """Insert a group of ``tenant_id`` and return its ID."""
    group_id = new_group_id()
    database.insert("acl_groups", group_id=group_id, tenant_id=tenant_id, name=name or group_id)
    return group_id


def _grant(database: _AccessDatabase, group_id: str, tenant_id: str, **target: object) -> None:
    """Insert a reader grant on the tenant, unless ``target`` names a project, source or role."""
    database.insert(
        "acl_grants",
        **{
            "grant_id": new_grant_id(),
            "group_id": group_id,
            "tenant_id": tenant_id,
            "role": GrantRole.READER.value,
            **target,
        },
    )


def _add_key(database: _AccessDatabase, tenant_id: str, **owner: object) -> str:
    """Insert a dev key of ``tenant_id`` owned as ``owner`` says, and return its ID."""
    key = generate_key("dev")
    database.insert(
        "acl_api_keys",
        key_id=key.key_id,
        tenant_id=tenant_id,
        secret_hash=key.secret_hash,
        environment="dev",
        created_at=NOW,
        expires_at=NOW + timedelta(days=7),
        **owner,
    )
    return key.key_id


def _source_target(source_key: str) -> dict[str, object]:
    """Return the grant columns that name one canary source under its own project."""
    source = CANARY_CORPUS.source(source_key)
    return {
        "project_id": canary_project_id(source.project_key),
        "source_id": canary_source_id(source_key),
    }


def _add_document(database: _AccessDatabase, tenant_id: str, **labels: object) -> None:
    """Insert a document of ``tenant_id`` with the ``project_id`` and ``source_id`` given."""
    item = uuid4().hex
    database.insert(
        "documents", document_id=f"doc_{item}", tenant_id=tenant_id, source_item_id=item, **labels
    )


def _labels(project_key: str, source_key: str) -> dict[str, object]:
    """Return the label columns that name a canary project and a canary source."""
    return {"project_id": canary_project_id(project_key), "source_id": canary_source_id(source_key)}


@pytest.fixture(params=SCHEMA_BACKENDS)
def database(request: pytest.FixtureRequest) -> Iterator[_AccessDatabase]:
    """Yield the migrated database with the canary tenants, projects and sources in it."""
    if request.param == "sqlite":
        engine: sa.Engine = request.getfixturevalue("migrated_sqlite")
        sync = SyncDatabase(
            engine.url.set(drivername="sqlite+aiosqlite"), enforce_foreign_keys=True
        )
    else:
        sync = SyncDatabase(request.getfixturevalue("acl_postgres_url"))
    try:
        access_database = _AccessDatabase(sync)
        _seed_canary(access_database)
        yield access_database
    finally:
        sync.close()


def test_membership_across_tenants_rejected(database: _AccessDatabase) -> None:
    """A CANARY-TENANT-A user cannot join a CANARY-TENANT-B group, whichever tenant the row names.

    Kills the mutants ``fk_acl_group_memberships_group`` on ``group_id`` alone and
    ``fk_acl_group_memberships_user`` on ``user_id`` alone.
    """
    user_id = _add_user(database, TENANT_A)
    group_id = _add_group(database, TENANT_B)

    for tenant_id, constraint in (
        (TENANT_A, "fk_acl_group_memberships_group"),
        (TENANT_B, "fk_acl_group_memberships_user"),
    ):
        with _foreign_key_refusal(database, constraint):
            database.insert(
                "acl_group_memberships", group_id=group_id, user_id=user_id, tenant_id=tenant_id
            )

    assert database.count("acl_group_memberships") == 0


def test_grant_on_other_tenants_project_rejected(database: _AccessDatabase) -> None:
    """A TENANT_A group cannot hold TENANT-B's project, whichever tenant the grant names.

    Kills the mutant ``fk_acl_grants_project`` on ``project_id`` alone.
    """
    group_id = _add_group(database, TENANT_A)

    for tenant_id, constraint in (
        (TENANT_A, "fk_acl_grants_project"),
        (TENANT_B, "fk_acl_grants_group"),
    ):
        with _foreign_key_refusal(database, constraint):
            _grant(database, group_id, tenant_id, project_id=canary_project_id(PROJECT_B))

    assert database.count("acl_grants") == 0


def test_source_grant_under_wrong_project_rejected(database: _AccessDatabase) -> None:
    """A source grant must name the project that owns the source.

    Kills the mutant ``fk_acl_grants_source`` without ``project_id``.
    """
    hr = _add_group(database, TENANT_A, name="HR")

    with _foreign_key_refusal(database, "fk_acl_grants_source"):
        _grant(
            database,
            hr,
            TENANT_A,
            project_id=canary_project_id(PROJECT_INTERNAL),
            source_id=canary_source_id("employees"),
        )

    assert database.count("acl_grants") == 0


def test_source_grant_without_project_rejected(database: _AccessDatabase) -> None:
    """A source grant without its project is refused, because MATCH SIMPLE skips the FK.

    Kills the mutant ``ck_acl_grants_source_names_project`` dropped.
    """
    hr = _add_group(database, TENANT_A, name="HR")

    with pytest.raises(IntegrityError, match="ck_acl_grants_source_names_project"):
        _grant(database, hr, TENANT_A, source_id=canary_source_id("employees"))


def test_project_grant_accepted(database: _AccessDatabase) -> None:
    """A grant on one project of the group's own tenant is stored."""
    engineering = _add_group(database, TENANT_A, name="Engineering")

    _grant(database, engineering, TENANT_A, project_id=canary_project_id(PROJECT_A))

    assert database.count("acl_grants") == 1


def test_all_tenants_grant_representable_only_without_project(database: _AccessDatabase) -> None:
    """An ALL-mode grant names no project or source.

    Kills the mutant ``ck_acl_grants_all_tenants_shape`` dropped.
    """
    admins = _add_group(database, TENANT_A, name="ACL-Admins")

    _grant(database, admins, TENANT_A, all_tenants=True)
    with pytest.raises(IntegrityError, match="ck_acl_grants_all_tenants_shape"):
        _grant(
            database, admins, TENANT_A, all_tenants=True, project_id=canary_project_id(PROJECT_A)
        )

    assert database.count("acl_grants") == 1


def test_grant_role_outside_the_three_roles_rejected(database: _AccessDatabase) -> None:
    """Kills the mutant ``ck_acl_grants_role`` dropped."""
    hr = _add_group(database, TENANT_A, name="HR")
    for role, source_key in zip(GrantRole, ("employees", "recruiting", "tech"), strict=True):
        _grant(database, hr, TENANT_A, role=role.value, **_source_target(source_key))

    with pytest.raises(IntegrityError, match="ck_acl_grants_role"):
        _grant(database, hr, TENANT_A, role="owner")

    assert database.count("acl_grants") == len(GrantRole)


def test_duplicate_grant_same_target_any_role_rejected(database: _AccessDatabase) -> None:
    """One group holds one grant per target, whatever its role, tenant targets included.

    Kills the mutants ``role`` added to ``uq_acl_grants_target`` and the target
    columns compared without ``coalesce``, which lets NULL targets repeat.
    """
    hr = _add_group(database, TENANT_A, name="HR")
    _grant(database, hr, TENANT_A)
    _grant(database, hr, TENANT_A, **_source_target("employees"))

    with pytest.raises(IntegrityError, match="uq_acl_grants_target"):
        _grant(database, hr, TENANT_A, role=GrantRole.ADMIN.value)
    with pytest.raises(IntegrityError, match="uq_acl_grants_target"):
        _grant(database, hr, TENANT_A, role=GrantRole.ADMIN.value, **_source_target("employees"))
    _grant(database, hr, TENANT_A, **_source_target("recruiting"))

    assert database.count("acl_grants") == 3


def test_all_tenants_grant_and_home_tenant_grant_cannot_coexist(
    database: _AccessDatabase,
) -> None:
    """A group's ALL grant takes the target slot of a grant on its own tenant.

    ``uq_acl_grants_target`` leaves ``all_tenants`` out on purpose, and the admin store
    matches targets the same way. Kills the mutant ``all_tenants`` added to the index.
    """
    admins = _add_group(database, TENANT_A, name="ACL-Admins")
    _grant(database, admins, TENANT_A, all_tenants=True)

    with pytest.raises(IntegrityError, match="uq_acl_grants_target"):
        _grant(database, admins, TENANT_A, role=GrantRole.ADMIN.value)

    assert database.count("acl_grants") == 1


@pytest.mark.parametrize(
    "owner_columns",
    [pytest.param(("user_id", "group_id"), id="both"), pytest.param((), id="neither")],
)
def test_key_names_exactly_one_owner(
    database: _AccessDatabase, owner_columns: tuple[str, ...]
) -> None:
    """Kills the mutant ``ck_acl_api_keys_one_owner`` dropped."""
    owners = {"user_id": _add_user(database, TENANT_A), "group_id": _add_group(database, TENANT_A)}

    with pytest.raises(IntegrityError, match="ck_acl_api_keys_one_owner"):
        _add_key(database, TENANT_A, **{column: owners[column] for column in owner_columns})

    assert database.count("acl_api_keys") == 0


def test_two_keys_cannot_share_a_secret_hash(database: _AccessDatabase) -> None:
    """A secret hash names one key, so a lookup by hash finds at most one.

    Kills the mutant ``uq_acl_api_keys_secret_hash`` dropped. SQLite names the column
    of a violated unique index, PostgreSQL the index.
    """
    group_id = _add_group(database, TENANT_A)
    key = generate_key("dev")
    stored = {
        "tenant_id": TENANT_A,
        "group_id": group_id,
        "secret_hash": key.secret_hash,
        "environment": "dev",
        "created_at": NOW,
        "expires_at": NOW + timedelta(days=7),
    }
    database.insert("acl_api_keys", key_id=key.key_id, **stored)

    with pytest.raises(
        IntegrityError, match=r"uq_acl_api_keys_secret_hash|acl_api_keys\.secret_hash"
    ):
        database.insert("acl_api_keys", key_id=generate_key("dev").key_id, **stored)

    assert database.count("acl_api_keys") == 1


_OWNERS: Mapping[str, tuple[str, str, str, Callable[[_AccessDatabase, str], str]]] = {
    "user": ("acl_users", "user_id", "fk_acl_api_keys_user", _add_user),
    "group": ("acl_groups", "group_id", "fk_acl_api_keys_group", _add_group),
}


@pytest.mark.parametrize("owner_kind", sorted(_OWNERS))
def test_key_owner_from_other_tenant_rejected(database: _AccessDatabase, owner_kind: str) -> None:
    """A TENANT-B key cannot belong to a TENANT_A user or group.

    Kills the mutants ``fk_acl_api_keys_user`` and ``fk_acl_api_keys_group`` without
    ``tenant_id``.
    """
    _, owner_column, constraint, add_owner = _OWNERS[owner_kind]
    owner_id = add_owner(database, TENANT_A)

    with _foreign_key_refusal(database, constraint):
        _add_key(database, TENANT_B, **{owner_column: owner_id})

    assert database.count("acl_api_keys") == 0


@pytest.mark.parametrize("owner_kind", sorted(_OWNERS))
def test_owner_with_key_cannot_be_deleted(database: _AccessDatabase, owner_kind: str) -> None:
    """Kills the mutant ON DELETE CASCADE on the key's owner foreign key."""
    table_name, owner_column, constraint, add_owner = _OWNERS[owner_kind]
    owner_id = add_owner(database, TENANT_A)
    key_id = _add_key(database, TENANT_A, **{owner_column: owner_id})

    with _foreign_key_refusal(database, constraint):
        database.delete(table_name, **{owner_column: owner_id})

    assert [row[0] for row in database.rows("acl_api_keys")] == [key_id]


def test_database_restricts_deleting_a_group_named_by_memberships_or_grants(
    database: _AccessDatabase,
) -> None:
    """A raw DELETE of a group with a member or a grant, or of a member, changes nothing.

    Kills the mutant ON DELETE CASCADE on ``fk_acl_group_memberships_group``,
    ``fk_acl_grants_group`` or ``fk_acl_group_memberships_user``.
    """
    user_id = _add_user(database, TENANT_A)
    with_member = _add_group(database, TENANT_A)
    with_grant = _add_group(database, TENANT_A)
    database.insert(
        "acl_group_memberships", group_id=with_member, user_id=user_id, tenant_id=TENANT_A
    )
    _grant(database, with_grant, TENANT_A)
    tables = ("acl_users", "acl_groups", "acl_group_memberships", "acl_grants")
    before = {table_name: database.rows(table_name) for table_name in tables}

    for table_name, column, row_id, constraint in (
        ("acl_groups", "group_id", with_member, "fk_acl_group_memberships_group"),
        ("acl_groups", "group_id", with_grant, "fk_acl_grants_group"),
        ("acl_users", "user_id", user_id, "fk_acl_group_memberships_user"),
    ):
        with _foreign_key_refusal(database, constraint):
            database.delete(table_name, **{column: row_id})

    assert {table_name: database.rows(table_name) for table_name in tables} == before


def test_email_differing_only_in_case_is_the_same_person(database: _AccessDatabase) -> None:
    """Kills the mutant ``uq_acl_users_tenant_email`` on the raw ``email``."""
    _add_user(database, TENANT_A, email="hr.user@example.com")

    with pytest.raises(IntegrityError, match="uq_acl_users_tenant_email"):
        _add_user(database, TENANT_A, email="HR.User@example.com")
    _add_user(database, TENANT_B, email="hr.user@example.com")

    assert database.count("acl_users") == 2


def test_audit_log_update_and_delete_refused(database: _AccessDatabase) -> None:
    """UPDATE and DELETE over an entry are refused on both databases.

    SQLite also refuses an INSERT OR REPLACE over an entry, and PostgreSQL refuses
    TRUNCATE. The PostgreSQL trigger raises insufficient privilege, which the driver
    reports as ``ProgrammingError``; SQLite's raises ``IntegrityError``.

    Kills the mutants: the update and delete triggers missing on either database,
    ``trg_acl_audit_log_no_replace`` missing, which lets REPLACE delete an entry
    without firing the delete trigger, and ``trg_acl_audit_log_no_truncate`` missing.
    """
    refusal = ProgrammingError if database.is_postgres else IntegrityError
    entry = {
        "occurred_at": NOW,
        "tenant_id": TENANT_A,
        "actor": f"user:{new_user_id()}",
        "action": "grant.create",
        "target_kind": "grant",
        "target_id": new_grant_id(),
        "details": {"role": GrantRole.READER.value},
    }
    database.insert("acl_audit_log", **entry)
    before = database.rows("acl_audit_log")
    audit_id = before[0][0]

    with pytest.raises(refusal, match="append-only"):
        database.update("acl_audit_log", {"action": "grant.revoke"})
    with pytest.raises(refusal, match="append-only"):
        database.delete("acl_audit_log")
    if database.is_postgres:
        with pytest.raises(refusal, match="append-only"):
            database.sync.execute("TRUNCATE acl_audit_log")
    else:
        with pytest.raises(refusal, match="append-only"):
            database.replace("acl_audit_log", **{**entry, "audit_id": audit_id, "action": "forged"})
    database.insert("acl_audit_log", **entry)

    rows = database.rows("acl_audit_log")
    assert rows[0] == before[0]
    assert len(rows) == 2


def test_tenant_wildcard_rejected(database: _AccessDatabase) -> None:
    """Kills the mutant ``ck_tenants_concrete`` dropped."""
    with pytest.raises(IntegrityError, match="ck_tenants_concrete"):
        database.insert("tenants", tenant_id="*")


def test_document_source_from_other_project_rejected(database: _AccessDatabase) -> None:
    """A document's source must sit in the document's project and tenant.

    The TENANT_A source ``employees`` belongs to project A, so a document that names it under
    ``canary-internal-eng``, or under TENANT-B, is refused.

    Kills the mutant ``fk_documents_source_labels`` on ``source_id`` alone. The
    TENANT-B case pins ``tenant_id`` in the key.
    """
    with _foreign_key_refusal(database, "fk_documents_source_labels"):
        _add_document(database, TENANT_A, **_labels(PROJECT_INTERNAL, "employees"))
    with _foreign_key_refusal(database, "fk_documents_source_labels"):
        _add_document(database, TENANT_B, **_labels(PROJECT_A, "employees"))

    assert database.count("documents") == 0


def test_document_source_without_project_rejected(database: _AccessDatabase) -> None:
    """A document that names a source names its project too.

    MATCH SIMPLE skips the label key when ``project_id`` is NULL, so only the check
    stops a source label that could name any source of any tenant. From migration 0054
    ``ck_documents_labels_complete`` holds that rule in place of 0052's check. Kills the
    mutant that drops 0052's check without the labels check in its place.
    """
    with pytest.raises(IntegrityError, match="ck_documents_labels_complete"):
        _add_document(database, TENANT_A, project_id=None, source_id=canary_source_id("employees"))

    assert database.count("documents") == 0


def test_unlabelled_document_still_accepted(database: _AccessDatabase) -> None:
    """A document with no project or source is stored, because the key is MATCH SIMPLE.

    Kills the mutant ``project_id`` or ``source_id`` made NOT NULL, which would refuse
    every document written before the labels backfill.
    """
    _add_document(database, TENANT_A, project_id=None, source_id=None)

    assert database.count("documents") == 1


def test_source_whose_project_is_in_another_tenant_rejected(database: _AccessDatabase) -> None:
    """A TENANT-B source cannot sit in a TENANT_A project.

    Kills the mutant ``fk_sources_project_tenant`` missing, which leaves only the
    foreign key on ``project_id`` alone.
    """
    sources_before = database.count("sources")

    with _foreign_key_refusal(database, "fk_sources_project_tenant"):
        database.insert(
            "sources",
            id=f"src_{uuid4().hex}",
            tenant_id=TENANT_B,
            project_id=canary_project_id(PROJECT_A),
            connection_id="stray",
            source_key="stray",
            name="stray",
        )

    assert database.count("sources") == sources_before


def test_source_with_labelled_documents_cannot_be_deleted(database: _AccessDatabase) -> None:
    """A source row stays while a document names it, so a connection delete must keep it.

    Kills the mutants ON DELETE CASCADE on ``fk_documents_source_labels``, which drops
    the documents with their source, and the foreign key missing.
    """
    _add_document(database, TENANT_A, **_labels(PROJECT_A, "employees"))

    with _foreign_key_refusal(database, "fk_documents_source_labels"):
        database.delete("sources", id=canary_source_id("employees"))

    assert database.count("documents") == 1
    assert canary_source_id("employees") in {row[0] for row in database.rows("sources")}


def _schema_objects(path: Path) -> tuple[set[str], set[str]]:
    """Return the table names, and the keys, columns and triggers 0052 creates."""
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        others = {
            constraint["name"] or ""
            for table_name in ("projects", "sources")
            for constraint in inspector.get_unique_constraints(table_name)
        }
        others |= {
            foreign_key["name"] or ""
            for table_name in ("sources", "documents")
            for foreign_key in inspector.get_foreign_keys(table_name)
        }
        others |= {f"documents.{column['name']}" for column in inspector.get_columns("documents")}
        with engine.connect() as connection:
            others |= set(
                connection.scalars(sa.text("SELECT name FROM sqlite_master WHERE type = 'trigger'"))
            )
    finally:
        engine.dispose()
    return tables, others


def _seed_live_and_deleted_connection(path: Path) -> None:
    """Insert project A with a live source and a deleted one whose document names it."""
    sync = SyncDatabase(sa.make_url(f"sqlite+aiosqlite:///{path}"), enforce_foreign_keys=True)
    try:
        database = _AccessDatabase(sync)
        project_id = canary_project_id(PROJECT_A)
        database.insert("projects", id=project_id, tenant_id=TENANT_A)
        for source_key, status in (("employees", "active"), ("recruiting", "deleted")):
            database.insert(
                "sources",
                id=canary_source_id(source_key),
                tenant_id=TENANT_A,
                project_id=project_id,
                connection_id=source_key,
                source_key=source_key,
                status=status,
            )
        _add_document(database, TENANT_A, **_labels(PROJECT_A, "recruiting"))
    finally:
        sync.close()


def _ids(path: Path, statement: str) -> list[object]:
    """Return the first column of every row ``statement`` selects."""
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as connection:
            return [row[0] for row in _plain_rows(connection, statement)]
    finally:
        engine.dispose()


@pytest.mark.unit
def test_access_schema_round_trips_on_sqlite(tmp_path: Path) -> None:
    """Downgrading to 0051 removes every object 0052 adds, and upgrading restores them.

    The downgrade also deletes the rows of connections deleted without purge, because
    code at 0051 would list them as live. Kills the mutant downgrade without that
    DELETE. The live source, its project and the documents stay.
    """
    path = tmp_path / "control.db"
    config = _build_config(f"sqlite+aiosqlite:///{path}")
    created_objects = PARENT_UNIQUE_KEYS | SQLITE_AUDIT_TRIGGERS

    command.upgrade(config, "head")
    _seed_live_and_deleted_connection(path)
    documents_before = _ids(path, "SELECT document_id FROM documents")
    command.downgrade(config, "0051")
    tables_after_downgrade, objects_after_downgrade = _schema_objects(path)
    sources_after_downgrade = _ids(path, "SELECT id FROM sources")
    projects_after_downgrade = _ids(path, "SELECT id FROM projects")
    documents_after_downgrade = _ids(path, "SELECT document_id FROM documents")
    command.upgrade(config, "head")
    tables_after_upgrade, objects_after_upgrade = _schema_objects(path)

    assert not {name for name in tables_after_downgrade if name.startswith("acl_")}
    assert "tenants" not in tables_after_downgrade
    assert not (created_objects | LABEL_OBJECTS) & objects_after_downgrade
    assert sources_after_downgrade == [canary_source_id("employees")]
    assert projects_after_downgrade == [canary_project_id(PROJECT_A)]
    assert documents_after_downgrade == documents_before
    assert len(documents_before) == 1
    assert ACCESS_TABLES <= tables_after_upgrade
    assert created_objects | LABEL_OBJECTS <= objects_after_upgrade


_DOCUMENT_COLUMNS_AT_0051 = (
    "SELECT document_id, tenant_id, source_scope_id, connector_type, connection_id, "
    "source_item_id, active_document_version_id, created_at, updated_at FROM documents"
)


class _DocumentState:
    """The ``documents`` and ``document_versions`` rows and the schema around them.

    Args:
        path: SQLite file to read.
    """

    def __init__(self, path: Path) -> None:
        engine = sa.create_engine(f"sqlite:///{path}")
        try:
            inspector = sa.inspect(engine)
            self.indexes = {index["name"] for index in inspector.get_indexes("documents")}
            self.unique_keys = {
                constraint["name"] for constraint in inspector.get_unique_constraints("documents")
            }
            with engine.connect() as connection:
                self.documents = _plain_rows(connection, _DOCUMENT_COLUMNS_AT_0051)
                self.versions = _plain_rows(
                    connection, "SELECT * FROM document_versions ORDER BY document_version_id"
                )
                self.broken_references = _plain_rows(connection, "PRAGMA foreign_key_check")
                self.version_references = {
                    (row[2], row[3], row[4], row[6])
                    for row in _plain_rows(connection, "PRAGMA foreign_key_list(document_versions)")
                }
        finally:
            engine.dispose()


def _plain_rows(connection: sa.Connection, statement: str) -> list[tuple[object, ...]]:
    """Run ``statement`` and return its rows as tuples."""
    return [tuple(row) for row in connection.execute(sa.text(statement))]


def _seed_document_with_versions(path: Path) -> None:
    """Insert one document with an active and a retired version, as ingestion stores them."""
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        metadata = sa.MetaData()
        metadata.reflect(engine, only=["documents", "document_versions"])
        documents, versions = metadata.tables["documents"], metadata.tables["document_versions"]
        with engine.begin() as connection:
            connection.execute(
                sa.insert(documents).values(
                    **_row(
                        documents,
                        document_id="doc_rebuild",
                        tenant_id=TENANT_A,
                        source_item_id="DEMO-1",
                        active_document_version_id="ver_active",
                    )
                )
            )
            for version_id, status in (("ver_active", "ACTIVE"), ("ver_retired", "RETIRED")):
                connection.execute(
                    sa.insert(versions).values(
                        **_row(
                            versions,
                            document_version_id=version_id,
                            document_id="doc_rebuild",
                            status=status,
                        )
                    )
                )
    finally:
        engine.dispose()


@pytest.mark.unit
def test_documents_rebuild_keeps_versions_and_indexes(tmp_path: Path) -> None:
    """The SQLite copy of ``documents`` keeps its rows, versions, keys and indexes both ways.

    Kills the mutant that recreates ``documents`` from its model (drop and create)
    instead of copying it in batch mode, which loses every row.
    """
    path = tmp_path / "control.db"
    config = _build_config(f"sqlite+aiosqlite:///{path}")
    command.upgrade(config, "0051")
    _seed_document_with_versions(path)
    before = _DocumentState(path)

    command.upgrade(config, "head")
    after_upgrade = _DocumentState(path)
    command.downgrade(config, "0051")
    after_downgrade = _DocumentState(path)
    command.upgrade(config, "head")
    after_second_upgrade = _DocumentState(path)

    assert len(before.documents) == 1
    assert len(before.versions) == 2
    for state in (after_upgrade, after_downgrade, after_second_upgrade):
        assert state.documents == before.documents
        assert state.versions == before.versions
        assert state.indexes == before.indexes == DOCUMENT_INDEXES
        assert "uq_document_source_identity" in state.unique_keys
        assert state.broken_references == []
        assert state.version_references == before.version_references
        assert ("documents", "document_id", "document_id", "CASCADE") in state.version_references


@pytest.mark.unit
@pytest.mark.parametrize(
    ("column", "value", "check"),
    [
        pytest.param("key_id", "a" * 23 + "\x00", "ck_acl_api_keys_key_id", id="key-nul-padded"),
        pytest.param("key_id", "a" * 24 + "\x00zz", "ck_acl_api_keys_key_id", id="key-nul-tail"),
        pytest.param(
            "secret_hash", "b" * 63 + "\x00", "ck_acl_api_keys_hash", id="hash-nul-padded"
        ),
        pytest.param(
            "secret_hash", "b" * 64 + "\x00zz", "ck_acl_api_keys_hash", id="hash-nul-tail"
        ),
    ],
)
def test_sqlite_key_checks_refuse_an_embedded_nul(
    migrated_sqlite: sa.Engine, column: str, value: str, check: str
) -> None:
    """SQLite's key format checks count bytes as well as characters.

    ``length`` and GLOB stop at the first NUL, so a value padded or extended after one
    would pass them. PostgreSQL text cannot hold a NUL at all. Kills the mutants
    without the byte-length comparison in either check.
    """
    sync = SyncDatabase(
        migrated_sqlite.url.set(drivername="sqlite+aiosqlite"), enforce_foreign_keys=True
    )
    try:
        database = _AccessDatabase(sync)
        database.insert("tenants", tenant_id=TENANT_A)
        owner = _add_group(database, TENANT_A)
        valid = generate_key("dev")
        row = {"key_id": valid.key_id, "secret_hash": valid.secret_hash, column: value}

        with pytest.raises(IntegrityError, match=check):
            database.insert(
                "acl_api_keys",
                tenant_id=TENANT_A,
                group_id=owner,
                environment="dev",
                created_at=NOW,
                expires_at=NOW + timedelta(days=7),
                **row,
            )

        assert database.count("acl_api_keys") == 0
    finally:
        sync.close()
