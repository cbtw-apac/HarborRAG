"""Fill tenants and label every mappable document with its project and source.

``tenants`` gains every concrete tenant that projects, sources, source scopes, documents
and MCP keys name. Each document then takes ``source_id`` and ``project_id`` from the
``sources`` row whose ``(tenant_id, source_key)`` equals the document's ``(tenant_id,
connection_id)``, because ``connection_id`` holds the source key. A connection deleted
without purge keeps its row with status ``deleted``, so its documents are labelled with
that source too: they still belong to it. A document that matches no source of its own
tenant keeps NULL labels, and loses a project label it holds without a source. It is
counted in one INFO record per tenant and connection, whose message carries those IDs
and the count only. The walk commits one keyset page of documents at a time and changes
only rows without a source label, so a second run, or a run resumed after a failure,
leaves labelled rows alone. Vectors and graph nodes are not touched.

``ck_documents_labels_complete`` closes the MATCH SIMPLE gap of
``fk_documents_source_labels``: a document names both its project and its source, or
neither. It replaces 0052's ``ck_documents_source_names_project``, which only requires a
project when a source is named. On PostgreSQL the new check is added NOT VALID before
the walk; after the walk the check and ``fk_documents_source_labels`` are validated, then
the old check is dropped. On SQLite one copy of documents after the walk swaps the two
checks. ``source_id`` stays nullable, because ingestion does not write labels yet.

Revision ID: 0054
Revises: 0053

Phase: data
Reversible: yes; the downgrade clears the labels in the same committed batches, then
            restores 0052's check and drops the labels check; the key stays validated,
            and the tenants rows stay until 0052's downgrade drops the table
Touches: tenants and documents, about 92k rows on the largest deployment
Locks: row locks per committed batch of 5,000. On PostgreSQL every lock wait gives up
       after 5s: the walk sets a session lock_timeout and resets it after the last page,
       also when a page fails, and every other statement runs after SET LOCAL. The NOT
       VALID check is added after the fill, as the last statement before the walk's
       first commit, so its ACCESS EXCLUSIVE on documents covers no scan. After the
       walk, both VALIDATEs take SHARE UPDATE EXCLUSIVE on documents while they scan,
       then dropping the old check takes ACCESS EXCLUSIVE until the revision commits
       right after. The downgrade's add and drop take the same brief lock. SQLite
       copies documents in batch mode. Offline (--sql) mode emits no label walk.
Deploy: before the application release
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

import sqlalchemy as sa
from alembic import op

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None

BATCH_SIZE = 5_000
"""Documents per committed page, which bounds how long each page holds its row locks."""

logger = logging.getLogger("harborrag.migrations.0054")

_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
_SESSION_LOCK_TIMEOUT = "SET lock_timeout = '5s'"
_RESET_LOCK_TIMEOUT = "RESET lock_timeout"
_LABELS_CHECK = "ck_documents_labels_complete"
_LABELS_RULE = "(project_id IS NULL) = (source_id IS NULL)"
_SOURCE_CHECK = "ck_documents_source_names_project"
_SOURCE_RULE = "source_id IS NULL OR project_id IS NOT NULL"
_LABELS_KEY = "fk_documents_source_labels"

_ADD_LABELS_CHECK_NOT_VALID = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_constraint
        WHERE conname = 'ck_documents_labels_complete'
          AND conrelid = 'documents'::regclass
    ) THEN
        ALTER TABLE documents ADD CONSTRAINT ck_documents_labels_complete
            CHECK ((project_id IS NULL) = (source_id IS NULL)) NOT VALID;
    END IF;
END
$$
"""

_FILL_TENANTS = sa.text(
    """
    INSERT INTO tenants (tenant_id, created_at)
    SELECT named.tenant_id, CURRENT_TIMESTAMP
    FROM (
        SELECT tenant_id FROM projects
        UNION SELECT tenant_id FROM sources
        UNION SELECT tenant_id FROM source_scopes
        UNION SELECT tenant_id FROM documents
        UNION SELECT tenant_id FROM mcp_api_keys
    ) AS named
    WHERE named.tenant_id <> '*'
      AND NOT EXISTS (SELECT 1 FROM tenants WHERE tenants.tenant_id = named.tenant_id)
    """
)

_PAGE_END = sa.text(
    """
    SELECT max(page.document_id)
    FROM (
        SELECT document_id FROM documents
        WHERE document_id > :after
        ORDER BY document_id
        LIMIT :batch_size
    ) AS page
    """
)

_LABEL_PAGE = sa.text(
    """
    UPDATE documents
    SET source_id = (
            SELECT sources.id FROM sources
            WHERE sources.tenant_id = documents.tenant_id
              AND sources.source_key = documents.connection_id
        ),
        project_id = (
            SELECT sources.project_id FROM sources
            WHERE sources.tenant_id = documents.tenant_id
              AND sources.source_key = documents.connection_id
        )
    WHERE document_id > :after
      AND document_id <= :page_end
      AND source_id IS NULL
      AND (
          project_id IS NOT NULL
          OR EXISTS (
              SELECT 1 FROM sources
              WHERE sources.tenant_id = documents.tenant_id
                AND sources.source_key = documents.connection_id
          )
      )
    """
)

_CLEAR_PAGE = sa.text(
    """
    UPDATE documents
    SET project_id = NULL, source_id = NULL
    WHERE document_id > :after
      AND document_id <= :page_end
      AND (project_id IS NOT NULL OR source_id IS NOT NULL)
    """
)

_UNMAPPED = sa.text(
    """
    SELECT tenant_id, connection_id, count(*)
    FROM documents
    WHERE source_id IS NULL
    GROUP BY tenant_id, connection_id
    ORDER BY tenant_id, connection_id
    """
)


def _on_postgres() -> bool:
    """Whether the migration runs against Postgres, online or as emitted SQL."""
    return op.get_context().dialect.name == "postgresql"


def _bound_lock_waits() -> None:
    """Make every lock wait of the current transaction give up after 5s on PostgreSQL."""
    if _on_postgres():
        op.execute(_LOCK_TIMEOUT)


@contextmanager
def _row_lock_timeout(connection: sa.Connection) -> Iterator[None]:
    """Bound each page's row-lock wait on PostgreSQL, then reset the session's timeout.

    ``SET LOCAL`` does nothing outside a transaction, so the walk sets the session's
    ``lock_timeout``. The reset runs even when a page fails, so later revisions on the
    same connection never inherit it. SQLite has no lock timeout to set.

    Args:
        connection: The autocommit connection that runs the walk.
    """
    if not _on_postgres():
        yield
        return
    connection.execute(sa.text(_SESSION_LOCK_TIMEOUT))
    try:
        yield
    finally:
        connection.execute(sa.text(_RESET_LOCK_TIMEOUT))


def _walk_documents(page_update: sa.TextClause) -> None:
    """Run ``page_update`` on each keyset page of documents, committing every page.

    Pages follow ``document_id`` order, so the walk ends after the last document
    whatever ``page_update`` changed. Document IDs are never empty, so the first page
    starts after ``''``. ``BATCH_SIZE`` is read on each call.

    Args:
        page_update: Statement that changes the rows with ``document_id`` after
            ``:after`` and up to ``:page_end``.
    """
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        after = ""
        with _row_lock_timeout(connection):
            while (
                page_end := connection.scalar(_PAGE_END, {"after": after, "batch_size": BATCH_SIZE})
            ) is not None:
                connection.execute(page_update, {"after": after, "page_end": page_end})
                after = page_end


def _report_unmapped() -> None:
    """Log one record per tenant and connection whose documents still have no labels.

    The IDs and the count are in the message, which is all the console prints, and in
    the record's fields for a log collector.
    """
    for tenant_id, connection_id, documents_count in op.get_bind().execute(_UNMAPPED):
        logger.info(
            "labels_backfill.unmapped_documents tenant_id=%s connection_id=%s documents_count=%d",
            tenant_id,
            connection_id,
            documents_count,
            extra={
                "tenant_id": tenant_id,
                "connection_id": connection_id,
                "documents_count": documents_count,
            },
        )


def _document_checks() -> set[str | None]:
    """Return the names of the checks on documents, as SQLite reflects them."""
    checks = sa.inspect(op.get_bind()).get_check_constraints("documents")
    return {check["name"] for check in checks}


def _enforce_labels() -> None:
    """Enforce complete labels in place of 0052's check.

    On PostgreSQL the labels check and the labels key are validated before the old check
    is dropped, so the drop's ACCESS EXCLUSIVE lock covers no scan. Until the revision
    commits the old check stays, so 0052's downgrade still finds it after a failed run.
    SQLite swaps the checks in one copy of documents; the copy replaces a labels check of
    the same name, and a re-run that finds the old check gone leaves it gone.
    """
    if _on_postgres():
        op.execute(f"ALTER TABLE documents VALIDATE CONSTRAINT {_LABELS_CHECK}")
        op.execute(f"ALTER TABLE documents VALIDATE CONSTRAINT {_LABELS_KEY}")
        op.execute(f"ALTER TABLE documents DROP CONSTRAINT IF EXISTS {_SOURCE_CHECK}")
        return
    replaces_source_check = _SOURCE_CHECK in _document_checks()
    with op.batch_alter_table("documents") as batch:
        batch.create_check_constraint(_LABELS_CHECK, _LABELS_RULE)
        if replaces_source_check:
            batch.drop_constraint(_SOURCE_CHECK, type_="check")


def upgrade() -> None:
    """Fill tenants, label every mappable document, then enforce complete labels.

    On PostgreSQL the first transaction sets its lock timeout before the tenants fill.
    The NOT VALID check is added last in it, and the walk's autocommit block commits it
    at once, so its ACCESS EXCLUSIVE lock on documents never waits for the fill to scan.
    The transaction after the walk sets its own timeout before it counts the unmapped
    documents.
    """
    _bound_lock_waits()
    op.execute(_FILL_TENANTS)
    if _on_postgres():
        op.execute(_ADD_LABELS_CHECK_NOT_VALID)
    offline = op.get_context().as_sql
    if offline:
        op.execute("-- 0054 labels documents only when run against a database")
    else:
        _walk_documents(_LABEL_PAGE)
    _bound_lock_waits()
    if not offline:
        _report_unmapped()
    _enforce_labels()


def downgrade() -> None:
    """Clear the labels in committed batches, then restore 0052's check; keep the tenants.

    On PostgreSQL the restored check is NOT VALID, as 0052 left it, so its ACCESS
    EXCLUSIVE lock covers no scan.
    """
    if op.get_context().as_sql:
        op.execute("-- 0054 clears document labels only when run against a database")
    else:
        _walk_documents(_CLEAR_PAGE)
    _bound_lock_waits()
    if _on_postgres():
        op.execute(
            f"ALTER TABLE documents ADD CONSTRAINT {_SOURCE_CHECK} CHECK ({_SOURCE_RULE}) NOT VALID"
        )
        op.execute(f"ALTER TABLE documents DROP CONSTRAINT {_LABELS_CHECK}")
        return
    with op.batch_alter_table("documents") as batch:
        batch.create_check_constraint(_SOURCE_CHECK, _SOURCE_RULE)
        batch.drop_constraint(_LABELS_CHECK, type_="check")
