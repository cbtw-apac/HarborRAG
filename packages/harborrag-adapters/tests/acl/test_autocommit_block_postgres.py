"""The migration runner commits an ``autocommit_block`` on PostgreSQL, whose DDL is transactional."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from textwrap import dedent

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

import harborrag_adapters.repositories.database.control_plane as control_plane
from harborrag_adapters.repositories.database.control_plane.migrations import _build_config

pytestmark = [
    pytest.mark.integration,
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.xdist_group("acl_postgres"),
]

_PACKAGED_ENV = Path(control_plane.__file__).parent / "alembic" / "env.py"
_REVISIONS = {
    "r1": """
        op.create_table("t1", sa.Column("id", sa.Integer))
        with op.get_context().autocommit_block():
            op.execute("INSERT INTO t1 (id) VALUES (1)")
    """,
    "r2": """
        raise RuntimeError("boom")
    """,
}


def _script_directory(tmp_path: Path) -> Path:
    """Write the packaged env.py and the revisions r1 (commits a batch) and r2 (fails)."""
    scripts = tmp_path / "scripts"
    (scripts / "versions").mkdir(parents=True)
    shutil.copy(_PACKAGED_ENV, scripts / "env.py")
    (scripts / "script.py.mako").write_text("")
    previous = "None"
    for revision, upgrade_body in _REVISIONS.items():
        body = "\n".join(f"    {line}" for line in dedent(upgrade_body).strip("\n").splitlines())
        (scripts / "versions" / f"{revision}.py").write_text(
            "import sqlalchemy as sa\nfrom alembic import op\n\n"
            f"revision = {revision!r}\ndown_revision = {previous}\n\n"
            f"def upgrade() -> None:\n{body}\n\n\ndef downgrade() -> None:\n    pass\n"
        )
        previous = repr(revision)
    return scripts


async def _query(url: sa.URL, statement: str) -> list[tuple[object, ...]]:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            return [tuple(row) for row in (await connection.execute(sa.text(statement))).all()]
    finally:
        await engine.dispose()


async def test_a_committed_revision_survives_a_later_failing_one_on_postgresql(
    tmp_path: Path, empty_database_url: sa.URL
) -> None:
    """Kills the mutant that drops ``transaction_per_migration``; only PostgreSQL shows it.

    The SQLite unit variant cannot tell: the sqlite3 driver's legacy transaction
    control commits DDL issued before the first write, although SQLite itself could
    roll it back. Without one transaction per revision, PostgreSQL rolls r1's version
    stamp back with r2's failure, although the autocommit block already committed r1's
    batch.
    """
    config = _build_config(empty_database_url.render_as_string(hide_password=False))
    config.set_main_option("script_location", str(_script_directory(tmp_path)))

    with pytest.raises(RuntimeError, match="boom"):
        await asyncio.to_thread(command.upgrade, config, "head")

    assert await _query(empty_database_url, "SELECT id FROM t1") == [(1,)]
    assert await _query(empty_database_url, "SELECT version_num FROM alembic_version") == [("r1",)]
