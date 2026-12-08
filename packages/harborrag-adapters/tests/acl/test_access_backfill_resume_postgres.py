"""Migration 0054 resumes on PostgreSQL after an interrupted walk and ends with a validated check."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.exc import DBAPIError

from .sync_database import SyncDatabase
from .test_access_backfill_migration import (
    CPM,
    LABELS_CHECK,
    PREVIOUS_REVISION,
    REVISION,
    _at_previous_revision,
    _Document,
    _documents_of,
    _expected_labels,
    _labels,
    _Migrated,
    _revision,
    _seed_documents,
    _seed_sources,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.acl,
    pytest.mark.xdist_group("acl_postgres"),
]

_INTERRUPTED_DOCUMENT = "doc_07"
_CREATE_INTERRUPT_FUNCTION = """
CREATE FUNCTION interrupt_backfill() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'backfill interrupted';
END
$$
"""
_CREATE_INTERRUPT_TRIGGER = (
    "CREATE TRIGGER interrupt_backfill BEFORE UPDATE OF source_id ON documents "
    f"FOR EACH ROW WHEN (NEW.document_id = '{_INTERRUPTED_DOCUMENT}') "
    "EXECUTE FUNCTION interrupt_backfill()"
)
_LABELS_CHECK_STATES = (
    "SELECT convalidated FROM pg_catalog.pg_constraint "
    f"WHERE conname = '{LABELS_CHECK}' AND conrelid = 'documents'::regclass"
)


@pytest.fixture
def previous_postgres(empty_database_url: sa.URL) -> Iterator[_Migrated]:
    """Yield a new PostgreSQL database at 0053 with its Alembic config."""
    database, config = _at_previous_revision(empty_database_url)
    try:
        yield database, config
    finally:
        database.close()


def _labelled_documents(database: SyncDatabase) -> list[str]:
    """Return the IDs of the documents that carry a source label, in order."""
    return sorted(
        document_id for document_id, labels in _labels(database).items() if labels != (None, None)
    )


def test_interrupted_backfill_resumes_on_postgresql(
    previous_postgres: _Migrated, small_batches: None
) -> None:
    """A walk that fails in page two resumes to 0054 with one validated labels check.

    A trigger raises on the seventh document, so page one (five documents) commits, the
    revision stays at 0053 and the NOT VALID check stays behind, as a lock timeout leaves
    them. The resumed run must skip the add and validate the check.

    Kills the mutants: the DO-block guard removed (the re-add fails on resume with a
    duplicate constraint), and NOT VALID removed from the add (the check is then
    validated after the interrupted run, so it never waits for the walk).
    """
    del small_batches
    database, config = previous_postgres
    mapped = _documents_of((CPM,), per_source=12)
    unmapped = _Document("doc_13", mapped[0].tenant_id, "retired-before-0041")
    _seed_sources(database, CPM)
    _seed_documents(database, [*mapped, unmapped])
    database.execute(_CREATE_INTERRUPT_FUNCTION)
    database.execute(_CREATE_INTERRUPT_TRIGGER)

    with pytest.raises(DBAPIError, match="backfill interrupted"):
        command.upgrade(config, REVISION)
    after_interruption = (
        _revision(database),
        _labelled_documents(database),
        database.execute(_LABELS_CHECK_STATES),
    )
    database.execute("DROP TRIGGER interrupt_backfill ON documents")
    command.upgrade(config, REVISION)

    assert after_interruption == (
        PREVIOUS_REVISION,
        [document.document_id for document in mapped[:5]],
        [(False,)],
    )
    assert _revision(database) == REVISION
    assert _labels(database) == {
        **_expected_labels(mapped, CPM),
        unmapped.document_id: (None, None),
    }
    assert database.execute(_LABELS_CHECK_STATES) == [(True,)]
