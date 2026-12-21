"""Migration 0054 bounds every lock wait on PostgreSQL and keeps its DDL locks brief."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import harborrag_adapters.repositories.database.control_plane as control_plane

pytestmark = [pytest.mark.unit, pytest.mark.acl]

_MIGRATION = (
    Path(control_plane.__file__).parent / "alembic" / "versions" / "0054_access_labels_backfill.py"
)
_SET = "SET lock_timeout = '5s'"
_RESET = "RESET lock_timeout"
_SET_LOCAL = "SET LOCAL lock_timeout = '5s'"
_LABELS_CHECK = "ck_documents_labels_complete"
_SOURCE_CHECK = "ck_documents_source_names_project"
_LABELS_KEY = "fk_documents_source_labels"
_UNMAPPED_COUNT = "SELECT tenant_id, connection_id"
_ENTER = "<autocommit>"
_EXIT = "</autocommit>"


class _PageFailedError(RuntimeError):
    """A page UPDATE failed, as a lock timeout or a trigger would make it."""


class _RecordingConnection:
    """The connection the walk uses: one page of documents, then none.

    Args:
        calls: Shared record of every statement, in order.
        fail_pages: Raise on the first page UPDATE instead of running it.
    """

    def __init__(self, calls: list[str], *, fail_pages: bool) -> None:
        self._calls = calls
        self._fail_pages = fail_pages
        self._page_ends = iter(["doc_05", None])

    def scalar(self, statement: object, parameters: object = None) -> object:
        del parameters
        self._calls.append(_one_line(statement))
        return next(self._page_ends)

    def execute(self, statement: object, parameters: object = None) -> list[object]:
        del parameters
        sql = _one_line(statement)
        self._calls.append(sql)
        if self._fail_pages and sql.startswith("UPDATE documents"):
            raise _PageFailedError(sql[:40])
        return []


class _RecordingOp:
    """The slice of ``alembic.op`` the migration calls, recorded in order.

    Args:
        dialect: Dialect name the migration sees.
        fail_pages: Make the first page UPDATE raise.
        as_sql: Run as offline ``--sql`` mode, which emits statements without a database.
    """

    def __init__(self, dialect: str, *, fail_pages: bool = False, as_sql: bool = False) -> None:
        self.calls: list[str] = []
        self._dialect = dialect
        self._as_sql = as_sql
        self._connection = _RecordingConnection(self.calls, fail_pages=fail_pages)

    def get_context(self) -> SimpleNamespace:
        return SimpleNamespace(
            dialect=SimpleNamespace(name=self._dialect),
            as_sql=self._as_sql,
            autocommit_block=self._autocommit_block,
        )

    def document_checks(self) -> set[str | None]:
        """Stand in for SQLite reflection: documents still holds 0052's check."""
        return {_SOURCE_CHECK}

    def get_bind(self) -> _RecordingConnection:
        return self._connection

    def execute(self, statement: object) -> None:
        self.calls.append(_one_line(statement))

    @contextmanager
    def batch_alter_table(self, table_name: str) -> Iterator[SimpleNamespace]:
        def create_check_constraint(name: str, *_: object) -> None:
            self.calls.append(f"batch {table_name}: add {name}")

        def drop_constraint(name: str, **_: object) -> None:
            self.calls.append(f"batch {table_name}: drop {name}")

        yield SimpleNamespace(
            create_check_constraint=create_check_constraint, drop_constraint=drop_constraint
        )

    @contextmanager
    def _autocommit_block(self) -> Iterator[None]:
        self.calls.append(_ENTER)
        try:
            yield
        finally:
            self.calls.append(_EXIT)

    def walk(self) -> list[str]:
        """Return the statements run inside the autocommit block."""
        return self.calls[self.calls.index(_ENTER) + 1 : self.calls.index(_EXIT)]

    def before_walk(self) -> list[str]:
        """Return the statements of the transaction that the autocommit block commits."""
        return self.calls[: self.calls.index(_ENTER)]

    def after_walk(self) -> list[str]:
        """Return the statements of the transaction that commits with the revision."""
        return self.calls[self.calls.index(_EXIT) + 1 :]


def _one_line(statement: object) -> str:
    """Return the statement's SQL on one line."""
    return " ".join(str(statement).split())


def _opening(calls: list[str]) -> list[str]:
    """Return the first three words of each statement, enough to tell them apart."""
    return [" ".join(call.split()[:3]) for call in calls]


def _migration(op: _RecordingOp) -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0054", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = op  # type: ignore[attr-defined]  # the recording stand-in for alembic.op
    module._document_checks = op.document_checks  # type: ignore[attr-defined]
    return module


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_walk_sets_a_session_lock_timeout_and_resets_it_on_postgres(direction: str) -> None:
    """The walk runs between a session ``lock_timeout`` and its reset, in autocommit.

    Kills the mutants: the session SET missing, which lets a page wait on a row lock
    without bound, and the RESET missing, which leaves 5s on the connection for every
    later revision.
    """
    op = _RecordingOp("postgresql")

    getattr(_migration(op), direction)()

    walk = op.walk()
    assert walk[0] == _SET
    assert walk[-1] == _RESET
    assert [call for call in walk[1:-1] if "lock_timeout" in call] == []
    assert any(call.startswith("UPDATE documents") for call in walk)


def test_failed_page_still_resets_the_lock_timeout() -> None:
    """Kills the mutant that resets the timeout only after a walk that succeeded."""
    op = _RecordingOp("postgresql", fail_pages=True)

    with pytest.raises(_PageFailedError):
        _migration(op).upgrade()

    walk = op.walk()
    assert walk[0] == _SET
    assert walk[-2].startswith("UPDATE documents")
    assert walk[-1] == _RESET


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_sqlite_walk_sets_no_lock_timeout(direction: str) -> None:
    """Kills the mutant that sets the session timeout whatever the dialect."""
    op = _RecordingOp("sqlite")

    getattr(_migration(op), direction)()

    assert [call for call in op.calls if "lock_timeout" in call] == []


def test_postgres_upgrade_fills_tenants_then_adds_the_check_not_valid_behind_a_lock_timeout() -> (
    None
):
    """The first transaction sets ``SET LOCAL``, fills tenants, then adds the check last.

    The fill reads five tables and writes tenants, so its lock waits are bounded too.
    The add takes ACCESS EXCLUSIVE on documents, and the autocommit block commits it at
    once, so that lock covers no scan. Kills the mutants: ``SET LOCAL`` after the fill
    or missing, the NOT VALID add removed, and the tenants fill after the add, which
    holds ACCESS EXCLUSIVE on documents while the fill scans it.
    """
    op = _RecordingOp("postgresql")

    _migration(op).upgrade()

    before = op.before_walk()
    assert _opening(before) == ["SET LOCAL lock_timeout", "INSERT INTO tenants", "DO $$ BEGIN"]
    assert before[0] == _SET_LOCAL
    assert "IF NOT EXISTS" in before[2]
    assert f"ADD CONSTRAINT {_LABELS_CHECK}" in before[2]
    assert before[2].endswith("NOT VALID; END IF; END $$")


_ENFORCE_LABELS = [
    f"ALTER TABLE documents VALIDATE CONSTRAINT {_LABELS_CHECK}",
    f"ALTER TABLE documents VALIDATE CONSTRAINT {_LABELS_KEY}",
    f"ALTER TABLE documents DROP CONSTRAINT IF EXISTS {_SOURCE_CHECK}",
]
"""The statements that end the upgrade on PostgreSQL, in order."""


def test_postgres_upgrade_counts_validates_then_drops_the_old_check_behind_a_lock_timeout() -> None:
    """After the walk, ``SET LOCAL`` comes first, then the count, both VALIDATEs and the drop.

    Kills the mutants: ``SET LOCAL`` after the unmapped count, which lets the count wait
    on a lock without bound; the label key left NOT VALID; and the old check dropped
    before a VALIDATE, which holds ACCESS EXCLUSIVE on documents while it scans.
    """
    op = _RecordingOp("postgresql")

    _migration(op).upgrade()

    after = op.after_walk()
    assert after[0] == _SET_LOCAL
    assert after[1].startswith(_UNMAPPED_COUNT)
    assert after[2:] == _ENFORCE_LABELS


def test_postgres_downgrade_restores_the_old_check_behind_a_lock_timeout_after_the_walk() -> None:
    """The downgrade adds 0052's check back NOT VALID, then drops the labels check.

    Kills the mutants: no ``SET LOCAL`` before the DDL, the old check not restored, and
    the old check restored as valid, which scans documents under ACCESS EXCLUSIVE.
    """
    op = _RecordingOp("postgresql")

    _migration(op).downgrade()

    assert op.before_walk() == []
    assert op.after_walk() == [
        _SET_LOCAL,
        f"ALTER TABLE documents ADD CONSTRAINT {_SOURCE_CHECK} "
        "CHECK (source_id IS NULL OR project_id IS NOT NULL) NOT VALID",
        f"ALTER TABLE documents DROP CONSTRAINT {_LABELS_CHECK}",
    ]


def test_sqlite_upgrade_swaps_the_checks_in_one_copy() -> None:
    """Kills the mutant that adds the labels check but keeps 0052's check on SQLite."""
    op = _RecordingOp("sqlite")

    _migration(op).upgrade()

    assert op.after_walk()[-2:] == [
        f"batch documents: add {_LABELS_CHECK}",
        f"batch documents: drop {_SOURCE_CHECK}",
    ]


def test_offline_upgrade_emits_no_walk_and_still_enforces_the_labels() -> None:
    """Offline ``--sql`` mode emits the tenants fill and the DDL, but no walk or count.

    The emitted script has no database to page through, so it must not open an
    autocommit block or read documents. Kills the mutants that walk or count in offline
    mode, and the one that skips the DDL there.
    """
    op = _RecordingOp("postgresql", as_sql=True)

    _migration(op).upgrade()

    assert _ENTER not in op.calls
    assert not [call for call in op.calls if call.startswith(("UPDATE", _UNMAPPED_COUNT))]
    assert _opening(op.calls[:3]) == [
        "SET LOCAL lock_timeout",
        "INSERT INTO tenants",
        "DO $$ BEGIN",
    ]
    assert op.calls[3:] == [
        "-- 0054 labels documents only when run against a database",
        _SET_LOCAL,
        *_ENFORCE_LABELS,
    ]
