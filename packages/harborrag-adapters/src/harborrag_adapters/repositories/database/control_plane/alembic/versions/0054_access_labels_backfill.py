"""Fill tenants and label every mappable document with its project and source.

``tenants`` gains every concrete tenant that projects, sources, source scopes, documents
and MCP keys name. Each document then takes ``source_id`` and ``project_id`` from the
``sources`` row whose ``(tenant_id, source_key)`` equals the document's ``(tenant_id,
connection_id)``, because ``connection_id`` holds the source key. A connection deleted
without purge keeps its row with status ``deleted``, so its documents are labelled with
that source too: they still belong to it. A document that matches no source of its own
tenant keeps NULL labels and is counted in one INFO record per tenant and connection,
whose message carries those IDs and the count only. The walk commits one keyset page of
documents at a time and changes only unlabelled rows, so a second run, or a run resumed
after a failure, leaves labelled rows alone. Vectors and graph nodes are not touched.

``ck_documents_labels_complete`` closes the MATCH SIMPLE gap of
``fk_documents_source_labels``: a document names both its project and its source, or
neither. On PostgreSQL it is added NOT VALID before the walk and validated after it. On
SQLite it is added after the walk.

Revision ID: 0054
Revises: 0053

Phase: data
Reversible: yes; the downgrade clears the labels in the same committed batches, then
            drops the check; the tenants rows stay until 0052's downgrade drops the table
Touches: tenants and documents, about 92k rows on the largest deployment
Locks: row locks per committed batch of 5,000. On PostgreSQL every lock wait gives up
       after 5s: the walk sets a session lock_timeout and resets it after the last page,
       also when a page fails, and the tenants fill and the DDL run after SET LOCAL. The
       NOT VALID check is added after the fill, as the last statement before the walk's
       first commit, so its ACCESS EXCLUSIVE on documents covers no scan; dropping it
       takes the same brief lock. VALIDATE takes SHARE UPDATE EXCLUSIVE while it scans. SQLite copies
       documents in batch mode. Offline (--sql) mode emits no label walk.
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
      AND EXISTS (
          SELECT 1 FROM sources
          WHERE sources.tenant_id = documents.tenant_id
            AND sources.source_key = documents.connection_id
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


def _enforce_labels_check() -> None:
    """Validate the PostgreSQL check, or add the SQLite one.

    SQLite's batch copy replaces a check of the same name, so a second run leaves one.
    """
    if _on_postgres():
        op.execute(_LOCK_TIMEOUT)
        op.execute(f"ALTER TABLE documents VALIDATE CONSTRAINT {_LABELS_CHECK}")
        return
    with op.batch_alter_table("documents") as batch:
        batch.create_check_constraint(_LABELS_CHECK, _LABELS_RULE)


def upgrade() -> None:
    """Fill tenants, label every mappable document, then enforce complete labels.

    On PostgreSQL the first transaction sets its lock timeout before the tenants fill.
    The NOT VALID check is added last in it, and the walk's autocommit block commits it
    at once, so its ACCESS EXCLUSIVE lock on documents never waits for the fill to scan.
    """
    postgres = _on_postgres()
    if postgres:
        op.execute(_LOCK_TIMEOUT)
    op.execute(_FILL_TENANTS)
    if postgres:
        op.execute(_ADD_LABELS_CHECK_NOT_VALID)
    if op.get_context().as_sql:
        op.execute("-- 0054 labels documents only when run against a database")
    else:
        _walk_documents(_LABEL_PAGE)
        _report_unmapped()
    _enforce_labels_check()


def downgrade() -> None:
    """Clear the labels in committed batches, then drop the check; keep the tenants rows."""
    if op.get_context().as_sql:
        op.execute("-- 0054 clears document labels only when run against a database")
    else:
        _walk_documents(_CLEAR_PAGE)
    if _on_postgres():
        op.execute(_LOCK_TIMEOUT)
    with op.batch_alter_table("documents") as batch:
        batch.drop_constraint(_LABELS_CHECK, type_="check")
