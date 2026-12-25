"""Per-run connectors built from stored connections."""

from __future__ import annotations

import http.server
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from requests import Session

from harborrag_adapters.connectors.exceptions import AuthenticationError
from harborrag_adapters.connectors.github import GitHubConnector
from harborrag_adapters.connectors.harbor_connector import HarborConnector
from harborrag_adapters.connectors.local import LocalFileConnector
from harborrag_adapters.connectors.policies.network import (
    ALLOWED_HOSTS_VARIABLE,
    BlockedDestinationError,
    DestinationPolicy,
)
from harborrag_adapters.parsers import HarborParserFactory
from harborrag_core.domain.connection import ConnectionBuilder
from harborrag_core.ingestion.run_contracts import RunSettings
from harborrag_core.testing.control_plane_fakes import (
    FakeConnectionRepository,
    FakeConnectionRevisionRepository,
)
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_runtime.config.connectors.models import ConnectionValidationError
from harborrag_runtime.config.errors import ConnectorConfigurationError
from harborrag_runtime.connections import SecretUnavailableError, default_secret_resolver
from harborrag_runtime.ingestion.connections import (
    ConnectionHealth,
    ConnectionNotFoundError,
    ConnectionResolver,
    ConnectionUnavailableError,
    ConnectorPool,
    _narrow_capture_limits,
    build_connector,
)
from runtime_ingestion.connection_support import connection_row, resolved_connection

type ConnectionStores = tuple[FakeConnectionRepository, FakeConnectionRevisionRepository]

_GITHUB_ENV = {"TEST_GITHUB_TOKEN": "ghp_x"}


def _github_provider(connector: HarborConnector) -> GitHubConnector:
    assert isinstance(connector.provider, GitHubConnector)
    return connector.provider


def _github_session(connector: HarborConnector) -> Session:
    """Require the real HTTP session for the loopback policy tests."""
    session = getattr(_github_provider(connector).client, "session", None)
    assert isinstance(session, Session)
    return session


class _Closing:
    """Stand-in connector that records ``close``."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def stores() -> ConnectionStores:
    """Provide independent connection and revision stores for each test."""
    return FakeConnectionRepository(), FakeConnectionRevisionRepository()


async def _github(
    connections: FakeConnectionRepository, *, branch: str = "main", **changes: Any
) -> None:
    row = connection_row(
        "github",
        source_key="handbook",
        connection_id="handbook",
        credentials={"method": "pat", "token": {"secret_ref": "env:TEST_GITHUB_TOKEN"}},
        config={"owner": "acme", "repo": "handbook", "branch": branch},
        **changes,
    )
    existing = await connections.get_by_source_key(tenant_id="tenant-1", source_key="handbook")
    if existing is not None:
        row = ConnectionBuilder.from_existing(existing).config(row.config).build()
    await connections.put(row)


def _pool(revisions: FakeConnectionRevisionRepository, **kwargs: Any) -> ConnectorPool:
    kwargs.setdefault("destination_policy", DestinationPolicy())
    return ConnectorPool(
        revisions=revisions,
        secrets=default_secret_resolver(
            FakeSecrets(),
            environ=_GITHUB_ENV,
        ),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_resolver_validates_and_saves_the_run_snapshot(stores: ConnectionStores) -> None:
    """Verify the saved revision contains the reference without resolving it."""
    connections, revisions = stores
    await _github(connections)

    resolved = await ConnectionResolver(connections, revisions).resolve(
        tenant_id="tenant-1", source_key="handbook"
    )

    assert resolved.provider == "github"
    assert resolved.fingerprint.startswith("connection-")
    assert await revisions.get(tenant_id="tenant-1", fingerprint=resolved.fingerprint) == (
        resolved.snapshot
    )
    assert resolved.snapshot.secret_refs == ["env:TEST_GITHUB_TOKEN"]


@pytest.mark.asyncio
async def test_resolver_refuses_missing_deleting_and_invalid_connections(
    stores: ConnectionStores,
) -> None:
    """Reject a missing, deleting or invalid connection before building a connector."""
    connections, revisions = stores
    resolver = ConnectionResolver(connections, revisions)

    with pytest.raises(ConnectionNotFoundError):
        await resolver.resolve(tenant_id="tenant-1", source_key="missing")

    await _github(connections)
    await connections.set_status(tenant_id="tenant-1", source_key="handbook", status="deleting")
    with pytest.raises(ConnectionUnavailableError):
        await resolver.resolve(tenant_id="tenant-1", source_key="handbook")

    await connections.put(
        connection_row("jira", connection_id="broken", config={"jql": "x"}, credentials={})
    )
    with pytest.raises(ConnectionValidationError):
        await resolver.resolve(tenant_id="tenant-1", source_key="broken")


@pytest.mark.asyncio
async def test_a_change_reaches_the_next_run_on_every_worker_without_a_restart(
    stores: ConnectionStores,
) -> None:
    """Keep a running task pinned while a new task uses the edited revision."""
    connections, revisions = stores
    resolver = ConnectionResolver(connections, revisions)
    await _github(connections, branch="main")
    before = await resolver.resolve(tenant_id="tenant-1", source_key="handbook")
    first_worker, second_worker = _pool(revisions), _pool(revisions)
    running = await first_worker.connector(
        tenant_id="tenant-1", task_id="run-1", configuration_fingerprint=before.fingerprint
    )

    await _github(connections, branch="release")
    after = await resolver.resolve(tenant_id="tenant-1", source_key="handbook")

    assert after.fingerprint != before.fingerprint
    for worker in (first_worker, second_worker):
        next_run = await worker.connector(
            tenant_id="tenant-1", task_id="run-2", configuration_fingerprint=after.fingerprint
        )
        assert _github_provider(next_run).config.branch == "release"
    still_running = await second_worker.connector(
        tenant_id="tenant-1", task_id="run-1", configuration_fingerprint=before.fingerprint
    )
    assert _github_provider(running).config.branch == "main"
    assert _github_provider(still_running).config.branch == "main"


@pytest.mark.asyncio
async def test_activities_of_one_run_share_a_connector_and_each_run_gets_its_own(
    stores: ConnectionStores,
) -> None:
    """Reuse a connector within a run and isolate it across runs."""
    connections, revisions = stores
    await _github(connections)
    resolved = await ConnectionResolver(connections, revisions).resolve(
        tenant_id="tenant-1", source_key="handbook"
    )
    pool = _pool(revisions)
    fingerprint = resolved.fingerprint

    discovery = await pool.connector(
        tenant_id="tenant-1", task_id="run-1", configuration_fingerprint=fingerprint
    )
    fetch = await pool.connector(
        tenant_id="tenant-1", task_id="run-1", configuration_fingerprint=fingerprint
    )
    second_sync = await pool.connector(
        tenant_id="tenant-1", task_id="run-2", configuration_fingerprint=fingerprint
    )

    assert discovery is fetch
    assert second_sync is not discovery
    assert _github_provider(second_sync).config.token == _GITHUB_ENV["TEST_GITHUB_TOKEN"]


@pytest.mark.asyncio
async def test_whichever_activity_builds_the_connector_first_pins_its_capture_narrowing(
    stores: ConnectionStores,
) -> None:
    """Preserve the first activity's capture limits when a later fetch omits them."""
    connections, revisions = stores
    await _github(connections)
    resolved = await ConnectionResolver(connections, revisions).resolve(
        tenant_id="tenant-1", source_key="handbook"
    )
    pool = _pool(revisions)

    discovery = await pool.connector(
        tenant_id="tenant-1",
        task_id="run-1",
        configuration_fingerprint=resolved.fingerprint,
        run_settings=RunSettings("rev_1", max_document_mb=1),
    )
    fetch = await pool.connector(
        tenant_id="tenant-1",
        task_id="run-1",
        configuration_fingerprint=resolved.fingerprint,
    )

    assert discovery is fetch
    assert _github_provider(fetch).config.max_file_size_bytes == 1024 * 1024


@pytest.mark.asyncio
async def test_the_pool_closes_connectors_it_evicts_and_on_shutdown(
    stores: ConnectionStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Close both evicted and still-cached connectors."""
    connections, revisions = stores
    await _github(connections)
    resolved = await ConnectionResolver(connections, revisions).resolve(
        tenant_id="tenant-1", source_key="handbook"
    )
    built: list[_Closing] = []

    def _fake_build(*_args: object, **_kwargs: object) -> _Closing:
        built.append(_Closing())
        return built[-1]

    monkeypatch.setattr("harborrag_runtime.ingestion.connections.build_connector", _fake_build)
    pool = _pool(revisions, capacity=1)

    for task_id in ("run-1", "run-2"):
        await pool.connector(
            tenant_id="tenant-1", task_id=task_id, configuration_fingerprint=resolved.fingerprint
        )
    assert [connector.closed for connector in built] == [True, False]

    await pool.aclose()
    assert built[1].closed is True


@pytest.mark.asyncio
async def test_the_pool_refuses_unknown_snapshots_and_unreadable_secrets(
    stores: ConnectionStores,
) -> None:
    """Reject unknown revisions and keep custom variable names out of errors."""
    connections, revisions = stores
    await _github(connections)
    resolved = await ConnectionResolver(connections, revisions).resolve(
        tenant_id="tenant-1", source_key="handbook"
    )
    without_env = ConnectorPool(
        revisions=revisions,
        secrets=default_secret_resolver(FakeSecrets(), environ={}),
        destination_policy=DestinationPolicy(),
    )

    with pytest.raises(ConnectorConfigurationError, match="unknown"):
        await _pool(revisions).connector(
            tenant_id="tenant-1", task_id="run", configuration_fingerprint="connection-missing"
        )
    with pytest.raises(SecretUnavailableError, match="unset") as caught:
        await without_env.connector(
            tenant_id="tenant-1", task_id="run", configuration_fingerprint=resolved.fingerprint
        )
    assert "TEST_GITHUB_TOKEN" not in str(caught.value)


def test_build_connector_rejects_extensions_no_parser_can_read(tmp_path: Path) -> None:
    """Report only the extensions unsupported by the parser registry."""
    source = tmp_path / "docs"
    source.mkdir()
    resolved = resolved_connection(
        "local_file",
        config={"source_path": str(source), "allowed_extensions": ["md", "xyz", ".RTF"]},
    )

    with pytest.raises(ConnectorConfigurationError) as raised:
        build_connector(resolved.snapshot, {}, parser=HarborParserFactory().create_registry())

    message = str(raised.value)
    assert ".rtf" in message and ".xyz" in message and ".md" not in message


def test_capture_max_document_mb_narrows_but_never_raises_the_connection_ceiling(
    tmp_path: Path,
) -> None:
    """Apply the smaller of the run limit and the connection limit."""
    resolved = resolved_connection(
        "local_file", config={"source_path": str(tmp_path), "max_file_size_bytes": 10_000_000}
    )

    narrower = build_connector(
        resolved.snapshot, {}, run_settings=RunSettings("rev_1", max_document_mb=5)
    )
    assert isinstance(narrower.provider, LocalFileConnector)
    assert narrower.provider.config.max_file_size_bytes == 5 * 1024 * 1024

    wider = build_connector(
        resolved.snapshot, {}, run_settings=RunSettings("rev_1", max_document_mb=50)
    )
    assert isinstance(wider.provider, LocalFileConnector)
    assert wider.provider.config.max_file_size_bytes == 10_000_000

    unchanged = build_connector(resolved.snapshot, {})
    assert isinstance(unchanged.provider, LocalFileConnector)
    assert unchanged.provider.config.max_file_size_bytes == 10_000_000


def test_capture_file_types_narrows_allowed_extensions_to_the_intersection(
    tmp_path: Path,
) -> None:
    """Keep only file types that both the connection and run allow."""
    resolved = resolved_connection(
        "local_file",
        config={"source_path": str(tmp_path), "allowed_extensions": [".md", ".pdf", ".docx"]},
    )

    connector = build_connector(
        resolved.snapshot, {}, run_settings=RunSettings("rev_1", file_types=(".pdf", ".xyz"))
    )

    assert isinstance(connector.provider, LocalFileConnector)
    assert connector.provider.config.allowed_extensions == {".pdf"}


def test_capture_file_types_with_no_shared_extension_fails_instead_of_keeping_every_file(
    tmp_path: Path,
) -> None:
    """Reject an empty intersection because an empty filter permits every file."""
    resolved = resolved_connection(
        "local_file",
        config={"source_path": str(tmp_path), "allowed_extensions": [".md", ".pdf"]},
    )

    with pytest.raises(ConnectorConfigurationError, match=r"capture\.file_types"):
        build_connector(
            resolved.snapshot, {}, run_settings=RunSettings("rev_1", file_types=(".png",))
        )


def test_narrow_capture_limits_uses_the_attachment_field_name_when_present() -> None:
    """Apply the capture limit to connectors with a separate attachment size field."""
    config = SimpleNamespace(max_attachment_size_bytes=10_000_000)

    _narrow_capture_limits(config, RunSettings("rev_1", max_document_mb=5))

    assert config.max_attachment_size_bytes == 5 * 1024 * 1024


def test_narrow_capture_limits_is_a_noop_without_run_settings() -> None:
    """Preserve connection defaults when no run overrides are present."""
    config = SimpleNamespace(max_file_size_bytes=10_000_000, allowed_extensions={".pdf"})

    _narrow_capture_limits(config, None)

    assert config.max_file_size_bytes == 10_000_000
    assert config.allowed_extensions == {".pdf"}


@pytest.mark.asyncio
async def test_health_flags_rejected_credentials_and_clears_after_a_good_run(
    stores: ConnectionStores,
) -> None:
    """Clear an authentication failure on success without overriding other errors."""
    connections, _ = stores
    await _github(connections)
    health = ConnectionHealth(connections)

    await health.record_failure(
        tenant_id="tenant-1", source_key="handbook", error=RuntimeError("timeout")
    )
    assert (await _status(connections)) == "active"

    await health.record_failure(
        tenant_id="tenant-1", source_key="handbook", error=AuthenticationError("401")
    )
    assert (await _status(connections)) == "needs_reauth"

    await health.record_success(tenant_id="tenant-1", source_key="handbook")
    assert (await _status(connections)) == "active"

    await connections.set_status(tenant_id="tenant-1", source_key="handbook", status="error")
    await health.record_failure(
        tenant_id="tenant-1", source_key="handbook", error=AuthenticationError("401")
    )
    await health.record_success(tenant_id="tenant-1", source_key="handbook")
    assert (await _status(connections)) == "error"


async def _status(connections: FakeConnectionRepository) -> str:
    row = await connections.get_by_source_key(tenant_id="tenant-1", source_key="handbook")
    assert row is not None
    return row.status


@pytest.fixture
def local_server() -> Iterator[str]:
    """Serve a loopback endpoint for testing connector destination policies."""
    with http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://localhost:{server.server_port}/"
        finally:
            server.shutdown()
            thread.join()


async def _github_connector(
    stores: ConnectionStores, pool_policy: DestinationPolicy, task_id: str
) -> HarborConnector:
    connections, revisions = stores
    await _github(connections)
    resolved = await ConnectionResolver(connections, revisions).resolve(
        tenant_id="tenant-1", source_key="handbook"
    )
    pool = _pool(revisions, destination_policy=pool_policy)
    return await pool.connector(
        tenant_id="tenant-1", task_id=task_id, configuration_fingerprint=resolved.fingerprint
    )


@pytest.mark.asyncio
async def test_the_pool_gives_every_connector_its_destination_policy(
    stores: ConnectionStores, local_server: str
) -> None:
    """Honor the worker's explicit loopback allowance."""
    allowing = DestinationPolicy(hosts=frozenset({"localhost"}))

    connector = await _github_connector(stores, allowing, "run-1")

    assert _github_session(connector).get(local_server, timeout=5).status_code == 200


@pytest.mark.asyncio
async def test_the_pool_does_not_read_the_environment_for_each_connector(
    stores: ConnectionStores, local_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the destination policy fixed after the worker has read its environment."""
    connections, revisions = stores
    await _github(connections)
    resolved = await ConnectionResolver(connections, revisions).resolve(
        tenant_id="tenant-1", source_key="handbook"
    )
    monkeypatch.setenv(ALLOWED_HOSTS_VARIABLE, "localhost,127.0.0.0/8")
    pool = _pool(revisions, destination_policy=DestinationPolicy.from_environ())
    monkeypatch.setenv(ALLOWED_HOSTS_VARIABLE, "")

    for task_id in ("run-1", "run-2"):
        connector = await pool.connector(
            tenant_id="tenant-1", task_id=task_id, configuration_fingerprint=resolved.fingerprint
        )
        assert _github_session(connector).get(local_server, timeout=5).status_code == 200


@pytest.mark.asyncio
async def test_a_pool_policy_without_allowed_hosts_refuses_loopback_whatever_the_environment_says(
    stores: ConnectionStores, local_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prevent an environment change from overriding a restrictive pool policy."""
    monkeypatch.setenv(ALLOWED_HOSTS_VARIABLE, "localhost,127.0.0.0/8")

    connector = await _github_connector(stores, DestinationPolicy(), "run-1")

    with pytest.raises(BlockedDestinationError):
        _github_session(connector).get(local_server, timeout=5)


@pytest.mark.asyncio
async def test_a_connector_built_without_a_policy_reaches_public_addresses_only(
    stores: ConnectionStores, local_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Require an explicit policy before a standalone connector may use loopback."""
    connections, revisions = stores
    await _github(connections)
    resolved = await ConnectionResolver(connections, revisions).resolve(
        tenant_id="tenant-1", source_key="handbook"
    )
    secrets = await default_secret_resolver(FakeSecrets(), environ=_GITHUB_ENV).resolve_credentials(
        resolved.snapshot.credentials, tenant_id="tenant-1"
    )
    monkeypatch.setenv(ALLOWED_HOSTS_VARIABLE, "localhost,127.0.0.0/8")

    connector = build_connector(resolved.snapshot, secrets)

    with pytest.raises(BlockedDestinationError):
        _github_session(connector).get(local_server, timeout=5)


@pytest.mark.asyncio
async def test_a_refused_build_leaves_no_lock_behind(stores: ConnectionStores) -> None:
    """Every run has its own key, so a lock kept per refused run would pile up."""
    _, revisions = stores
    pool = _pool(revisions)

    for task_id in ("run-1", "run-2"):
        with pytest.raises(ConnectorConfigurationError, match="unknown"):
            await pool.connector(
                tenant_id="tenant-1",
                task_id=task_id,
                configuration_fingerprint="connection-missing",
            )

    assert not pool._locks
