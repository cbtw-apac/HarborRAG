"""The MCP reader composition owns only reader resources."""

from __future__ import annotations

import logging
import subprocess
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from harborrag_adapters.repositories import MCP_READER_LOGIN
from harborrag_adapters.repositories.database.control_plane.reader_grants import ReaderLoginReach
from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_core.contracts.reader import SourceListRequest
from harborrag_core.contracts.tools import ToolInvocationContext
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessContext
from harborrag_mcp_server.server import create_mcp_server
from harborrag_runtime.composition.readers import ReaderApplication, open_reader_application
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = pytest.mark.unit

_POSTGRES_URL = SecretStr("postgresql+asyncpg://reader:example@127.0.0.1:5432/harbor")
_GRANT_CHECK = (
    "harborrag_adapters.repositories.database.control_plane.reader_grants."
    "tables_beyond_reader_grants"
)
_CONNECT_RETRIEVAL = "harborrag_runtime.retrieval.composition.connect_retrieval_service"


def test_reader_import_does_not_load_optional_layers() -> None:
    """The reader application builds twelve tools, MCP serves five, and no optional layer loads."""
    script = """
import sys
from harborrag_runtime.composition.readers import open_reader_application
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_mcp_server.server import McpServer
application = open_reader_application(RuntimeSettings())
assert len(application.tools) == 12
assert len(McpServer(tools=application.tools).list_tools()) == 5
assert all(getattr(tool, 'runtime', None) is None for tool in application.tools)
for prefix in ('harborrag_runtime.memory', 'harborrag_runtime.chat',
               'harborrag_runtime.sdk',
               'harborrag_runtime.ingestion'):
    assert not any(name == prefix or name.startswith(prefix + '.') for name in sys.modules), prefix
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_reader_application_closes_its_service_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Starting the reader application twice connects once, and closing closes the service once."""
    service = type("Service", (), {"aclose": AsyncMock()})()
    connect = AsyncMock(return_value=service)
    monkeypatch.setattr(_CONNECT_RETRIEVAL, connect)
    application = open_reader_application(RuntimeSettings())

    await application.start()
    await application.start()
    await application.aclose()

    connect.assert_awaited_once()
    service.aclose.assert_awaited_once()


def _postgres_application(
    monkeypatch: pytest.MonkeyPatch,
    *,
    beyond: tuple[str, ...],
    login: str = MCP_READER_LOGIN,
    env: str = "dev",
) -> tuple[ReaderApplication, AsyncMock, AsyncMock]:
    """A Postgres-backed reader whose settings store, grants and retrieval are stand-ins."""
    check = AsyncMock(return_value=ReaderLoginReach(login=login, beyond=beyond))
    connect = AsyncMock(return_value=type("Service", (), {"aclose": AsyncMock()})())
    monkeypatch.setattr(_GRANT_CHECK, check)
    monkeypatch.setattr(_CONNECT_RETRIEVAL, connect)
    settings = RuntimeSettings(
        env=env,  # type: ignore[arg-type]  # one of the setting's own values
        control_db_url=_POSTGRES_URL,
        access_db_url=_POSTGRES_URL,
    )
    application = open_reader_application(settings)
    assert application.config_provider is not None
    monkeypatch.setattr(application.config_provider, "start", AsyncMock())
    return application, check, connect


@pytest.mark.asyncio
async def test_reader_application_refuses_to_start_when_the_mcp_login_reads_other_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader application refuses to start when the MCP login reaches other tables.

    Kills: ``dev`` exempting the MCP login too, not only a developer's own login.
    """
    application, _, connect = _postgres_application(
        monkeypatch, beyond=("ingestion_tasks", "write acl_api_keys", "database harbor")
    )

    try:
        with pytest.raises(HarborConfigurationError) as refused:
            await application.start()
    finally:
        await application.aclose()

    message = str(refused.value)
    assert message.startswith(
        "Postgres login harborrag_mcp reaches 3 tables, databases or schemas beyond its "
        "read-only MCP allow-list"
    )
    assert "apply the control-plane migrations" in message
    assert message.endswith(
        "remove the grant, membership or ownership behind each of: "
        "ingestion_tasks, write acl_api_keys, database harbor"
    )
    connect.assert_not_awaited()


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize("env", ["staging", "prod"])
async def test_reader_application_refuses_any_over_privileged_login_outside_dev(
    monkeypatch: pytest.MonkeyPatch, env: str
) -> None:
    """Outside dev a login of any name is held to the allow-list, and the error names it.

    The fix it is told is to use the MCP login: no migration changes another login's grants.

    Kills: the refusal kept for ``harborrag_mcp`` alone, and an error that sends the operator
    of another login to the migrations.
    """
    _access_resources(monkeypatch, AsyncMock())
    application, _, connect = _postgres_application(
        monkeypatch, beyond=("connections", "write documents"), login="harbor_owner", env=env
    )

    try:
        with pytest.raises(HarborConfigurationError) as refused:
            await application.start()
    finally:
        await application.aclose()

    assert str(refused.value) == (
        "Postgres login harbor_owner reaches 2 tables, databases or schemas beyond its "
        "read-only MCP allow-list; point HARBORRAG_CONTROL_DB_URL at the harborrag_mcp login, "
        "or remove the grant, membership or ownership behind each of: "
        "connections, write documents"
    )
    connect.assert_not_awaited()


@pytest.mark.acl
@pytest.mark.asyncio
async def test_reader_application_warns_about_another_over_privileged_login_in_dev(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """In dev another login is served, with one warning that counts what it reaches.

    Kills: a developer's own database refused in dev, and one served without a word.
    """
    _access_resources(monkeypatch, AsyncMock())
    application, _, connect = _postgres_application(
        monkeypatch, beyond=("connections", "write documents"), login="harbor_owner"
    )

    try:
        with caplog.at_level(logging.WARNING, logger="harborrag.runtime.composition"):
            await application.start()
    finally:
        await application.aclose()

    connect.assert_awaited_once()
    (record,) = [record for record in caplog.records if record.name.endswith(".composition")]
    assert record.levelno == logging.WARNING
    assert "reader.control_login_over_privileged reached_count=2" in record.getMessage()
    assert "HARBORRAG_CONTROL_DB_URL" in record.getMessage()


@pytest.mark.asyncio
async def test_reader_application_starts_when_the_mcp_login_reads_only_its_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader application starts after the grant check passes for the allow-listed tables."""
    application, check, connect = _postgres_application(monkeypatch, beyond=())

    try:
        await application.start()
    finally:
        await application.aclose()

    check.assert_awaited_once_with(application._config_engine)
    connect.assert_awaited_once()


@pytest.mark.asyncio
async def test_reader_application_checks_no_grants_over_sqlite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over SQLite the reader application does not check database grants."""
    check = AsyncMock()
    monkeypatch.setattr(_GRANT_CHECK, check)
    monkeypatch.setattr(_CONNECT_RETRIEVAL, AsyncMock())
    application = open_reader_application(RuntimeSettings())

    await application.start()
    await application.aclose()

    check.assert_not_awaited()


_OPEN_ACCESS = "harborrag_runtime.composition.access.open_access_resources"


def _access_resources(monkeypatch: pytest.MonkeyPatch, start: AsyncMock) -> SimpleNamespace:
    """Make the next access composition return stand-in resources that start with ``start``."""
    resources = SimpleNamespace(service=object(), start=start, aclose=AsyncMock())
    monkeypatch.setattr(_OPEN_ACCESS, lambda settings: resources)
    return resources


@pytest.mark.acl
@pytest.mark.asyncio
async def test_reader_application_shares_checks_and_closes_its_access_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The application exposes one access service, checks its login at start, then closes it.

    Kills: an access login left unchecked at start, and its pool left open on close.
    """
    resources = _access_resources(monkeypatch, AsyncMock())
    connect = AsyncMock(return_value=type("Service", (), {"aclose": AsyncMock()})())
    monkeypatch.setattr(_CONNECT_RETRIEVAL, connect)
    application = open_reader_application(RuntimeSettings())

    await application.start()
    await application.aclose()

    assert application.access is resources.service
    resources.start.assert_awaited_once()
    resources.aclose.assert_awaited_once()


@pytest.mark.acl
@pytest.mark.asyncio
async def test_reader_application_closes_retrieval_before_the_access_pool_it_lends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing the application closes retrieval first, then the access pool retrieval borrows.

    Kills: the access pool disposed while retrieval, whose checks read through it, is still open.
    """
    closed: list[str] = []
    resources = _access_resources(monkeypatch, AsyncMock())
    resources.aclose = AsyncMock(side_effect=lambda: closed.append("access"))
    service = SimpleNamespace(aclose=AsyncMock(side_effect=lambda: closed.append("retrieval")))
    monkeypatch.setattr(_CONNECT_RETRIEVAL, AsyncMock(return_value=service))
    application = open_reader_application(RuntimeSettings())

    await application.start()
    await application.aclose()

    assert closed == ["retrieval", "access"]


@pytest.mark.acl
@pytest.mark.asyncio
async def test_reader_application_closes_the_access_pool_when_retrieval_fails_to_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retrieval close that fails still disposes of the access pool, and its error propagates.

    Kills: the access close skipped after a retrieval close failure (the ``finally`` removed),
    which leaks the access pool's connections at every shutdown whose retrieval close fails.
    """
    failure = ExceptionGroup("retrieval close failed", [ConnectionError("vector store")])
    resources = _access_resources(monkeypatch, AsyncMock())
    service = SimpleNamespace(aclose=AsyncMock(side_effect=failure))
    monkeypatch.setattr(_CONNECT_RETRIEVAL, AsyncMock(return_value=service))
    application = open_reader_application(RuntimeSettings())
    await application.start()

    with pytest.raises(ExceptionGroup) as raised:
        await application.aclose()

    assert raised.value is failure
    service.aclose.assert_awaited_once()
    resources.aclose.assert_awaited_once()


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["settings provider", "settings pool"])
async def test_reader_application_closes_every_resource_after_a_failed_close(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """A settings provider or settings pool that fails to close still lets the rest close.

    The resources close in their usual order, and the failure propagates once all have.

    Kills: the close chain stopped at a failed settings provider close (no ``finally``
    after it) or at a failed settings pool close (no ``finally`` after that), which
    leaves retrieval and the access pool open at every such shutdown.
    """
    closed: list[str] = []
    failure = ConnectionError(failing)

    def closer(name: str) -> AsyncMock:
        """Return a close that records ``name``, and raises when ``name`` is the failing one."""

        def close() -> None:
            closed.append(name)
            if name == failing:
                raise failure

        return AsyncMock(side_effect=close)

    resources = _access_resources(monkeypatch, AsyncMock())
    resources.aclose = closer("access pool")
    application, _, connect = _postgres_application(monkeypatch, beyond=())
    connect.return_value = SimpleNamespace(aclose=closer("retrieval"))
    await application.start()
    assert application.config_provider is not None
    monkeypatch.setattr(application.config_provider, "aclose", closer("settings provider"))
    monkeypatch.setattr(
        application, "_config_engine", SimpleNamespace(dispose=closer("settings pool"))
    )

    with pytest.raises(ConnectionError) as raised:
        await application.aclose()

    assert raised.value is failure
    assert closed == ["settings provider", "settings pool", "retrieval", "access pool"]


@pytest.mark.acl
@pytest.mark.asyncio
async def test_reader_application_refuses_a_writable_access_login_before_retrieval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An access login that can write to an access table stops the start before retrieval.

    Kills: the access login's check run after retrieval connects, or not at all.
    """
    refusal = HarborConfigurationError("HARBORRAG_ACCESS_DB_URL names a login that can write")
    _access_resources(monkeypatch, AsyncMock(side_effect=refusal))
    connect = AsyncMock()
    monkeypatch.setattr(_CONNECT_RETRIEVAL, connect)
    application = open_reader_application(RuntimeSettings())

    try:
        with pytest.raises(HarborConfigurationError, match="HARBORRAG_ACCESS_DB_URL"):
            await application.start()
    finally:
        await application.aclose()

    connect.assert_not_awaited()


def _source_request() -> SourceListRequest:
    """A source listing, the simplest read a facade offers."""
    access = AccessContext(principal_id="reader", tenant_id=TenantId("acme"))
    return SourceListRequest(access=access)


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize("refused", ["reader login", "access login"])
async def test_a_facade_call_before_start_is_refused_with_an_over_privileged_login(
    monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    """A read before ``start`` meets the same login checks, and connects no retrieval backend.

    Kills: either login check run by ``start`` alone, so a caller that skips ``start`` reads
    through a login that can write.
    """
    refusal = HarborConfigurationError("HARBORRAG_ACCESS_DB_URL names a login that can write")
    access_check = AsyncMock(side_effect=refusal if refused == "access login" else None)
    _access_resources(monkeypatch, access_check)
    application, _, connect = _postgres_application(
        monkeypatch, beyond=("write acl_api_keys",) if refused == "reader login" else ()
    )
    connect.return_value = SimpleNamespace(list_readable_sources=AsyncMock(), aclose=AsyncMock())

    try:
        with pytest.raises(HarborConfigurationError):
            await application.knowledge.list_sources(_source_request())
    finally:
        await application.aclose()

    connect.assert_not_awaited()


@pytest.mark.acl
@pytest.mark.asyncio
async def test_the_login_checks_run_once_for_facade_calls_a_start_and_a_failed_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both logins are checked once, whoever connects retrieval first and however often.

    The first connect fails after the checks passed, so the second one must not repeat them.

    Kills: checks repeated by ``start`` after a facade call, or by each retry while a
    retrieval backend is down, which queries the control database on every read.
    """
    resources = _access_resources(monkeypatch, AsyncMock())
    application, reader_check, connect = _postgres_application(monkeypatch, beyond=())
    service = SimpleNamespace(list_readable_sources=AsyncMock(), aclose=AsyncMock())
    connect.side_effect = [ConnectionError("vector store"), service]

    try:
        with pytest.raises(ConnectionError):
            await application.knowledge.list_sources(_source_request())
        reader_check.assert_awaited_once()
        resources.start.assert_awaited_once()
        await application.knowledge.list_sources(_source_request())
        await application.start()
    finally:
        await application.aclose()

    reader_check.assert_awaited_once()
    resources.start.assert_awaited_once()
    assert connect.await_count == 2


@pytest.mark.asyncio
async def test_reader_invocation_uses_shared_execution_audit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A reader tool call writes the shared execution audit without opening retrieval."""
    audit_path = tmp_path / "execution.jsonl"
    monkeypatch.setenv("HARBORRAG_TOOL_EXECUTION_AUDIT_PATH", str(audit_path))
    application = open_reader_application(RuntimeSettings())
    context = ToolInvocationContext(
        AccessContext(principal_id="reader", tenant_id=TenantId("acme"))
    )

    result = await application.invoker.invoke("describe_graph", {}, context=context)

    assert result["ok"] is True
    assert "tool_execution_completed" in audit_path.read_text()
    assert application._service is None


@pytest.mark.asyncio
async def test_reader_application_offers_a_tenant_directory_only_over_postgres() -> None:
    """The reader application offers a tenant directory over Postgres and none over SQLite."""
    over_postgres = open_reader_application(RuntimeSettings(control_db_url=_POSTGRES_URL))
    over_sqlite = open_reader_application(RuntimeSettings())
    try:
        assert over_postgres.tenant_directory is not None
        assert over_sqlite.tenant_directory is None
    finally:
        await over_postgres.aclose()
        await over_sqlite.aclose()


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("postgresql+asyncpg://mcp:url-a@b:url-secret/c@db.internal/x", "is not a valid"),
        ("postgresql+asyncpg//mcp:url-secret@db.internal/x", "is not a valid"),
        ("url-secret-pasted-as-the-url", "is not a valid"),
        ("postgresql://mcp:url-secret@db.internal/x", "names no installed async"),
        ("postgres://mcp:url-secret@db.internal/x", "names no installed async"),
    ],
    ids=["unencoded_password", "unparsable", "not_a_url", "no_async_driver", "unknown_database"],
)
def test_reader_application_names_an_unusable_control_url_and_never_quotes_it(
    url: str, problem: str
) -> None:
    """A control database URL no engine can be built from is refused by the setting's name.

    Kills: the engine built outside the check the access URL passes, and a URL of an unknown
    scheme taken for SQLite, whose login is then never checked.
    """
    settings = RuntimeSettings(control_db_url=SecretStr(url), access_db_url=_POSTGRES_URL)

    with pytest.raises(HarborConfigurationError) as refused:
        open_reader_application(settings)

    assert str(refused.value).startswith(f"HARBORRAG_CONTROL_DB_URL {problem}")
    text = "".join(traceback.format_exception(refused.value))
    assert "url-secret" not in text
    assert "db.internal" not in text


def test_mcp_factory_uses_reader_application_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """The MCP factory uses the reader application's tool catalog, not its own."""
    application = open_reader_application(RuntimeSettings())

    def unexpected_catalog(*args: object, **kwargs: object) -> None:
        raise AssertionError("MCP must use the reader application's bound catalog")

    monkeypatch.setattr(
        "harborrag_mcp_server.server.server.build_reader_tool_catalog", unexpected_catalog
    )
    assert create_mcp_server(runtime=application, allow_unauthenticated_local=True)
