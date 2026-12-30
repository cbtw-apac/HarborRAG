"""The read-only checks ``make acl-e2e-stack`` runs before it resets and tests the dev stack."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import socket
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import scripts.acl_e2e_preflight as preflight
import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import create_async_engine

from harborrag_adapters.repositories.database.control_plane import migrations
from harborrag_app.cli import environment as cli_environment

pytestmark = pytest.mark.acl

ENV_FILE_VARIABLES = (
    "CONNECTOR_ENV_FILE",
    "PARSER_ENV_FILE",
    "MODEL_ENV_FILE",
    "DATABASE_ENV_FILE",
    "API_ENV_FILE",
)
"""The variables that point the CLI's environment loader at each checkout env file."""
SENTINEL = "Sentinel-Password-1410"
"""A password no output may ever hold."""
STACK_DSN = f"postgresql+asyncpg://harborrag:{SENTINEL}@127.0.0.1:1/harborrag"
"""A PostgreSQL URL that names no live server; tests that reach it stub the revision read."""
HEAD = migrations.head_revision("sqlite://")
BEHIND = min(preflight.shipped_revisions() - {HEAD})
"""A revision this checkout ships below its head."""
AHEAD = "9999_ahead_of_head"
"""A revision this checkout does not ship, as newer code would stamp."""
SOURCE_ROOT = "/data/sources"
REDIRECT_TARGET = "/elsewhere"
"""Where the stub stack's redirects point."""
REDIRECTS = range(300, 400)
SERVER_POLL = 0.01
"""Seconds between the stub server's checks for shutdown."""
READ_REVISION = preflight.read_revision
"""The real revision read, for the tests that reach a database."""
PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
NO_PROXY_VARIABLES = ("NO_PROXY", "no_proxy")
SHORT_TIMEOUT = timedelta(seconds=0.2)
"""The timeout the timeout tests set, so a request that never ends gives up at once."""
TIMEOUT_BOUND = 3.0
"""Seconds a timeout test may take; the preflight's own timeouts are longer than this."""


@dataclass
class StubStack:
    """A loopback HTTP server standing in for the API and the MCP server.

    Attributes:
        url: Its base URL.
        statuses: The status each path answers; any other path answers 404. A redirect
            points at ``REDIRECT_TARGET``, which answers 200.
        requested: Every path requested, in order.
    """

    url: str
    statuses: dict[str, int] = field(
        default_factory=lambda: {"/readyz": 200, "/healthz": 200, REDIRECT_TARGET: 200}
    )
    requested: list[str] = field(default_factory=list)


@dataclass
class RevisionReads:
    """A stand-in for the revision read, answering ``revision``.

    Attributes:
        revision: What every read returns.
        dsns: The database URL of each read, in order.
    """

    revision: str | None = HEAD
    dsns: list[str] = field(default_factory=list)

    async def __call__(self, dsn: str) -> str | None:
        """Record ``dsn`` and return ``revision``."""
        self.dsns.append(dsn)
        return self.revision


@dataclass
class Harness:
    """The stub stack, the stand-in revision read and the scratch checkout of one test.

    Attributes:
        stack: The stub API and MCP server.
        reads: The stand-in for the revision read.
        checkout: The scratch checkout root.
        monkeypatch: Sets and removes variables for the test.
        capsys: Captures what the preflight prints.
    """

    stack: StubStack
    reads: RevisionReads
    checkout: Path
    monkeypatch: pytest.MonkeyPatch
    capsys: pytest.CaptureFixture[str]

    def set(self, variable: str, value: str | None) -> None:
        """Export ``value`` as ``variable``, or remove ``variable`` when ``value`` is None."""
        if value is None:
            self.monkeypatch.delenv(variable, raising=False)
        else:
            self.monkeypatch.setenv(variable, value)

    def refusal(self) -> str:
        """Run the preflight, require exit 2 and one line on stderr, and return that line."""
        assert preflight.main() == preflight.REFUSED
        captured = self.capsys.readouterr()
        assert captured.out == ""
        (line,) = captured.err.splitlines()
        return line


@contextlib.contextmanager
def _stub_server() -> Iterator[StubStack]:
    """Serve a stub stack on a free loopback port until the block ends."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    stub = StubStack(f"http://127.0.0.1:{server.server_address[1]}")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            stub.requested.append(self.path)
            status = stub.statuses.get(self.path, 404)
            self.send_response(status)
            if status in REDIRECTS:
                self.send_header("Location", REDIRECT_TARGET)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, log_format: str, *args: object) -> None:
            del log_format, args

    server.RequestHandlerClass = Handler
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL}, daemon=True
    )
    thread.start()
    try:
        yield stub
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def stack() -> Iterator[StubStack]:
    """Serve a stub API and MCP server on a free loopback port."""
    with _stub_server() as stub:
        yield stub


@pytest.fixture
def silent_port() -> Iterator[int]:
    """Return a loopback port that accepts connections and never answers."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        yield listener.getsockname()[1]


def _first_refusal_within_bound() -> str | None:
    """Run the checks, failing the test when they take longer than ``TIMEOUT_BOUND``."""
    return asyncio.run(asyncio.wait_for(preflight.first_refusal(), TIMEOUT_BOUND))


@pytest.fixture(autouse=True)
def checkout(tmp_path: Path, stack: StubStack, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point every setting the preflight reads at the stub stack and at scratch env files.

    The checkout's real env files and the developer's running stack are never read, and
    ``os.environ`` is put back whole, since the CLI's loader writes it directly.
    """
    saved = dict(os.environ)
    for variable in ENV_FILE_VARIABLES:
        monkeypatch.setenv(variable, str(tmp_path / "env" / variable.lower()))
    monkeypatch.setenv(preflight.ENVIRONMENT, "dev")
    monkeypatch.setenv(preflight.API_URL, stack.url)
    monkeypatch.setenv(preflight.MCP_URL, f"{stack.url}/mcp")
    monkeypatch.setenv(preflight.CONTROL_DB_URL, STACK_DSN)
    monkeypatch.setenv(preflight.LOCAL_SOURCE_ROOT, SOURCE_ROOT)
    monkeypatch.setattr(cli_environment, "_stack_tenant_id", cli_environment.stack_tenant_id())
    monkeypatch.setattr(preflight, "find_legacy_checkout", lambda: None)
    yield tmp_path
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def harness(
    stack: StubStack,
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Harness:
    """Return the test's harness, with a revision read that answers the head revision."""
    reads = RevisionReads()
    monkeypatch.setattr(preflight, "read_revision", reads)
    return Harness(stack, reads, checkout, monkeypatch, capsys)


@pytest.mark.unit
def test_preflight_passes_on_a_ready_stack(harness: Harness) -> None:
    """A dev stack that is ready, at this checkout's head, with a source root passes.

    Kills the mutants: a probe of the wrong path, such as ``/healthz`` on the API; a
    revision compared against something other than the packaged head.
    """
    assert preflight.main() == 0

    assert harness.stack.requested == ["/readyz", "/healthz"]
    assert harness.reads.dsns == [STACK_DSN]
    assert harness.capsys.readouterr().err == ""


@pytest.mark.unit
@pytest.mark.parametrize(
    ("exported", "api_file", "exit_code"),
    [
        ("prod", None, preflight.REFUSED),
        (None, None, preflight.REFUSED),
        (None, "HARBORRAG_ENV=staging\n", preflight.REFUSED),
        (None, "HARBORRAG_ENV=dev\n", 0),
    ],
    ids=["exported-prod", "unnamed", "file-staging", "file-dev"],
)
def test_preflight_refuses_outside_dev(
    exported: str | None, api_file: str | None, exit_code: int, harness: Harness
) -> None:
    """Outside dev, or with nothing naming the environment, it refuses before any request.

    The checkout's ``env/.env.api`` names the environment when nothing is exported, as it
    does for the canary reset. Kills the mutants: the settings' ``dev`` default taken when
    nothing names the environment; the checkout's ``env/.env.api`` ignored; the environment
    checked after the stack or the database was already reached.
    """
    harness.set(preflight.ENVIRONMENT, exported)
    if api_file is not None:
        (harness.checkout / "env").mkdir(exist_ok=True)
        (harness.checkout / "env" / ".env.api").write_text(api_file, encoding="utf-8")
        harness.monkeypatch.setattr(preflight, "find_legacy_checkout", lambda: harness.checkout)

    if exit_code == 0:
        assert preflight.main() == 0
        return
    assert preflight.ENVIRONMENT in harness.refusal()
    assert harness.stack.requested == []
    assert harness.reads.dsns == []


@pytest.mark.unit
@pytest.mark.parametrize("variable", [preflight.API_URL, preflight.MCP_URL])
@pytest.mark.parametrize(
    "url",
    [
        "http://192.0.2.10:8000",
        "file:///etc/passwd",
        "http://localhost.example.com",
        "http://127.0.0.1:not-a-port",
        "http://[::1",
    ],
)
def test_preflight_calls_only_loopback_urls(variable: str, url: str, harness: Harness) -> None:
    """A stack URL off this machine is refused before any request goes to it.

    The suites stop the local PostgreSQL, so the stack they test must be the local one.
    Kills the mutants: whatever URL the variable holds requested; a malformed URL let
    through as a traceback.
    """
    harness.set(variable, url)

    assert variable in harness.refusal()
    assert harness.reads.dsns == []


@pytest.mark.unit
@pytest.mark.parametrize("status", [204, 299, 302, 503])
def test_preflight_refuses_a_stack_that_is_not_ready(status: int, harness: Harness) -> None:
    """An API whose ``/readyz`` answers anything but exactly 200 is refused with the hint.

    Kills the mutants: any answer taken as ready; any 2xx answer taken as ready; a redirect
    followed to wherever it points.
    """
    harness.stack.statuses["/readyz"] = status

    line = harness.refusal()

    assert line == f"{harness.stack.url}/readyz answered {status}; {preflight.REBUILD}"
    assert harness.stack.requested == ["/readyz"]
    assert harness.reads.dsns == []


@pytest.mark.unit
def test_preflight_ignores_the_proxy_settings(harness: Harness) -> None:
    """Proxy variables in the environment never route a probe through a proxy.

    Kills the mutant that lets the client read the environment, which sends the probes to
    the proxy instead of the stack.
    """
    with _stub_server() as proxy:
        for variable in PROXY_VARIABLES:
            harness.set(variable, proxy.url)
        for variable in NO_PROXY_VARIABLES:
            harness.set(variable, None)

        assert preflight.main() == 0

    assert proxy.requested == []
    assert harness.stack.requested == ["/readyz", "/healthz"]


@pytest.mark.unit
def test_preflight_gives_up_on_a_stack_that_never_answers(
    silent_port: int, harness: Harness
) -> None:
    """A stack that accepts the connection and never answers is refused after 5 seconds.

    The test shortens the timeout. Kills the mutants: no timeout on the request, which hangs
    the preflight; a timeout other than ``REQUEST_TIMEOUT``, or a different 5 seconds.
    """
    assert preflight.REQUEST_TIMEOUT == timedelta(seconds=5)
    harness.monkeypatch.setattr(preflight, "REQUEST_TIMEOUT", SHORT_TIMEOUT)
    harness.set(preflight.API_URL, f"http://127.0.0.1:{silent_port}")

    line = _first_refusal_within_bound()

    assert line == (
        f"http://127.0.0.1:{silent_port}/readyz did not answer (ReadTimeout); {preflight.REBUILD}"
    )


@pytest.mark.unit
def test_preflight_gives_up_on_a_database_that_never_answers(
    silent_port: int, harness: Harness
) -> None:
    """A database that accepts the connection and never answers is refused after 10 seconds.

    The test shortens the timeout. Kills the mutants: no timeout on the read, which leaves
    the driver's own 60 seconds; a timeout other than ``DATABASE_TIMEOUT``, or a different
    10 seconds.
    """
    assert preflight.DATABASE_TIMEOUT == timedelta(seconds=10)
    harness.monkeypatch.setattr(preflight, "DATABASE_TIMEOUT", SHORT_TIMEOUT)
    harness.monkeypatch.setattr(preflight, "read_revision", READ_REVISION)
    harness.set(
        preflight.CONTROL_DB_URL,
        f"postgresql+asyncpg://harborrag:{SENTINEL}@127.0.0.1:{silent_port}/harborrag",
    )

    line = _first_refusal_within_bound()

    assert line == f"cannot read the database {preflight.CONTROL_DB_URL} names (TimeoutError)"


@pytest.mark.unit
def test_preflight_refuses_a_stack_that_does_not_answer(harness: Harness) -> None:
    """An API that refuses the connection is named with the error's type and the hint.

    Kills the mutants: a connection error let through as a traceback; a user name and
    password in the variable printed with the URL.
    """
    harness.set(preflight.API_URL, f"http://harborrag:{SENTINEL}@127.0.0.1:1")

    line = harness.refusal()

    assert line == f"http://127.0.0.1:1/readyz did not answer (ConnectError); {preflight.REBUILD}"


@pytest.mark.unit
@pytest.mark.parametrize("status", [404, 503])
def test_preflight_refuses_when_the_mcp_server_is_down(status: int, harness: Harness) -> None:
    """An MCP server whose ``/healthz`` is not 200 is refused before the database is read.

    Without it the parity cases fail on a connection error after the reset already ran.
    Kills the mutants: no MCP check; the check probing the ``/mcp`` path instead of
    ``/healthz`` at its origin.
    """
    harness.stack.statuses["/healthz"] = status

    line = harness.refusal()

    assert line.endswith(preflight.START_MCP)
    assert harness.stack.requested == ["/readyz", "/healthz"]
    assert harness.reads.dsns == []


@pytest.mark.unit
@pytest.mark.parametrize("dsn", [None, "sqlite+aiosqlite:///./harborrag_control.db"])
def test_preflight_refuses_a_control_database_that_is_not_postgresql(
    dsn: str | None, harness: Harness
) -> None:
    """Without the stack's PostgreSQL in ``HARBORRAG_CONTROL_DB_URL``, it refuses.

    The default is a local SQLite file, whose revision says nothing about the stack. Kills
    the mutant that compares the revision of whatever database the settings fall back to.
    """
    harness.set(preflight.CONTROL_DB_URL, dsn)

    assert preflight.CONTROL_DB_URL in harness.refusal()
    assert harness.reads.dsns == []


@pytest.mark.unit
@pytest.mark.parametrize("revision", [BEHIND, None])
def test_preflight_refuses_when_the_database_is_behind_head(
    revision: str | None, harness: Harness
) -> None:
    """A database below this checkout's head, or never migrated, gets the rebuild hint.

    Kills the mutant without the revision check: the reset's CLI start then migrates the
    dev database ahead of the images the stack runs.
    """
    harness.reads.revision = revision

    line = harness.refusal()

    assert line == (
        f"the control database is at revision {revision or 'none'}, not this checkout's "
        f"head {HEAD}; {preflight.REBUILD}"
    )


@pytest.mark.unit
def test_preflight_refuses_when_the_database_is_ahead_of_head(harness: Harness) -> None:
    """A database at a revision this checkout does not ship gets the restore hint.

    Rebuilding from this checkout cannot fix it: the API it builds refuses to start on a
    newer schema. Kills the mutants: the rebuild hint given for every revision; a revision
    this checkout ships taken as ahead.
    """
    harness.reads.revision = AHEAD

    line = harness.refusal()

    assert line == (
        f"the control database is at revision {AHEAD}, ahead of this checkout's head {HEAD}; "
        f"{preflight.RESTORE}"
    )


@pytest.mark.unit
def test_preflight_names_a_database_with_two_stamped_revisions(
    acl_sqlite_template: Path, harness: Harness
) -> None:
    """A database whose ``alembic_version`` holds two rows is named by its variable only.

    Alembic then cannot name one current revision. Kills the mutants: that error let
    through as a traceback; its message printed.
    """
    copy = harness.checkout / "control.db"
    shutil.copyfile(acl_sqlite_template, copy)
    with sqlite3.connect(copy) as connection:
        connection.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (BEHIND,))

    async def read_two_rows(dsn: str) -> str | None:
        del dsn
        return await READ_REVISION(f"sqlite+aiosqlite:///{copy}")

    harness.monkeypatch.setattr(preflight, "read_revision", read_two_rows)

    line = harness.refusal()

    assert line == f"cannot read the database {preflight.CONTROL_DB_URL} names (CommandError)"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("dsn", "error"),
    [
        (STACK_DSN, "ConnectionRefusedError"),
        (f"postgresql+asyncpg://harborrag:{SENTINEL}@127.0.0.1:not-a-port/db", "ValueError"),
        (f"postgresql+asyncpg://harborrag:{SENTINEL}@127.0.0.1:99999/db", "OverflowError"),
        (f"postgresql+asyncpg://harborrag:{SENTINEL}@127.0.0.1:1/db?sslmode=on", "TypeError"),
        (f"postgresql://harborrag:{SENTINEL}@127.0.0.1:1/db", "ModuleNotFoundError"),
    ],
    ids=["refused", "malformed-port", "port-out-of-range", "unknown-option", "missing-driver"],
)
def test_preflight_never_prints_the_database_url(dsn: str, error: str, harness: Harness) -> None:
    """A database it cannot read is named by its variable and the error's type only.

    Kills the mutants: the error's message printed, which can name the host, the port or
    the user; an unreadable database let through as a traceback.
    """
    harness.monkeypatch.setattr(preflight, "read_revision", READ_REVISION)
    harness.set(preflight.CONTROL_DB_URL, dsn)

    line = harness.refusal()

    assert line == f"cannot read the database {preflight.CONTROL_DB_URL} names ({error})"
    assert SENTINEL not in line


@pytest.mark.unit
@pytest.mark.parametrize("value", [None, "  "])
def test_preflight_names_the_missing_source_root(value: str | None, harness: Harness) -> None:
    """Without ``HARBORRAG_LOCAL_SOURCE_ROOT`` the reset cannot write its corpus, so it refuses.

    Kills the mutants: no source-root check; a blank value taken as set.
    """
    harness.set(preflight.LOCAL_SOURCE_ROOT, value)

    assert preflight.LOCAL_SOURCE_ROOT in harness.refusal()


@pytest.mark.unit
def test_preflight_reads_the_checkout_env_files_first(harness: Harness) -> None:
    """The database and the source root come from ``env/.env.database``, as the CLI reads them.

    Kills the mutant that skips the CLI's environment loader, so the preflight checks
    another database than the one the reset writes.
    """
    database_file = harness.checkout / "env" / "database_env_file"
    database_file.parent.mkdir(exist_ok=True)
    database_file.write_text(
        f"HARBORRAG_CONTROL_DB_URL={STACK_DSN}\nHARBORRAG_LOCAL_SOURCE_ROOT={SOURCE_ROOT}\n",
        encoding="utf-8",
    )
    harness.set(preflight.CONTROL_DB_URL, None)
    harness.set(preflight.LOCAL_SOURCE_ROOT, None)

    assert preflight.main() == 0
    assert harness.reads.dsns == [STACK_DSN]


def _stamp(url: str, revision: str) -> None:
    """Stamp the SQLite database at ``url``'s path with ``revision``, without Alembic."""
    with sqlite3.connect(sa.make_url(url).database or "") as connection:
        connection.execute("UPDATE alembic_version SET version_num = ?", (revision,))


def _forbid_migrations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every way of migrating or stamping the database raise."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the preflight must not migrate or stamp the database")

    monkeypatch.setattr(migrations, "run_migrations", refuse)
    for name in ("upgrade", "downgrade", "stamp"):
        monkeypatch.setattr(command, name, refuse)


@pytest.mark.unit
def test_the_revision_read_changes_nothing(
    acl_sqlite_template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revision read returns the stamp of a real database and leaves it as it was.

    Kills the mutants: a read that migrates the database to head first, so a database
    behind the images reads as current; a read of anything but ``alembic_version``.
    """
    copy = tmp_path / "control.db"
    shutil.copyfile(acl_sqlite_template, copy)
    url = f"sqlite+aiosqlite:///{copy}"
    _stamp(url, BEHIND)
    _forbid_migrations(monkeypatch)

    revision = asyncio.run(preflight.read_revision(url))

    assert revision == BEHIND
    with sqlite3.connect(copy) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (BEHIND,)
        ]


@pytest.mark.integration
@pytest.mark.xdist_group("acl_postgres")
@pytest.mark.asyncio
async def test_preflight_runs_no_migration(
    acl_postgres_url: sa.URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On PostgreSQL the checks pass at head and refuse behind it, and migrate nothing.

    Kills the mutants: a preflight that migrates or stamps the database, which would hide
    the drift it exists to find; a revision read that fails on asyncpg.
    """
    owner_url = acl_postgres_url.render_as_string(hide_password=False)
    monkeypatch.setenv(preflight.CONTROL_DB_URL, owner_url)
    _forbid_migrations(monkeypatch)
    engine = create_async_engine(owner_url)
    try:
        at_head = await preflight.first_refusal()
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :revision"),
                {"revision": BEHIND},
            )
        behind = await preflight.first_refusal()
        async with engine.connect() as connection:
            stamped = (
                await connection.execute(sa.text("SELECT version_num FROM alembic_version"))
            ).all()
    finally:
        await engine.dispose()

    assert at_head is None
    assert behind is not None
    assert behind.endswith(preflight.REBUILD)
    assert BEHIND in behind
    assert [row[0] for row in stamped] == [BEHIND]
