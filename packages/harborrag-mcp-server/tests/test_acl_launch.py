"""The launched MCP server: one access service, the stdio key, refused settings, the preflight.

Every key is synthetic and lives in memory. A test never prints one.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path

import fastmcp
import pytest
from acl_support import (
    KEY_ENVIRONMENT,
    RECORDING_PROBE,
    CanaryAccess,
    RecordingTool,
    canary_access,
)
from fastmcp.exceptions import ToolError

import harborrag_mcp_server
import harborrag_mcp_server.__main__ as cli
import harborrag_runtime.composition.access as access_composition
import harborrag_runtime.composition.readers as readers
from harborrag_core.contracts.errors import HarborAuthError
from harborrag_core.security.api_keys import generate_key
from harborrag_engine.security import AccessService, AccessServiceOptions
from harborrag_engine.tools.references import KnowledgeReferenceStore
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.server import McpServer, create_mcp_server
from harborrag_mcp_server.server.callers import KeyAccessToken, caller_of_token
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = [pytest.mark.unit, pytest.mark.acl]

OWNER_TOKEN = "local-test-token-that-is-at-least-32-bytes"
HR_USER = "hr.user"
API_KEY_VARIABLE = "HARBORRAG_MCP_API_KEY"
MALFORMED_KEY = "hrk_dev_v1_not-a-key-secret"
OTHER_ENVIRONMENT = "prod"
PAST_CACHE_TTL = 61
UNAVAILABLE_TEXT = "unavailable: permissions could not be read; retry later"
UNAUTHENTICATED_TEXT = "unauthenticated: invalid API key"
LEAKED_VALUE = "leak-7f3a"
PACKAGED_CONFIG = Path(harborrag_mcp_server.__file__).parent / "defaults" / "mcp.yaml"
_LAUNCH_VARIABLES = (
    API_KEY_VARIABLE,
    "HARBORRAG_MCP_AUTH_MODE",
    "HARBORRAG_MCP_ALLOWED_HOSTS",
    "HARBORRAG_MCP_ALLOW_INSECURE_BIND",
    "HARBORRAG_MCP_CONFIG_PATH",
    "HARBORRAG_MCP_KEY_STORE",
    "HARBORRAG_MCP_KEYS_PATH",
    "HARBORRAG_MCP_READER_TENANT_ID",
    "HARBORRAG_CORPUS_ACCESS_MODE",
    "HARBORRAG_CORPUS_SHARED_TENANT_ID",
    "HARBORRAG_ENV",
)


class _PipedInput(StringIO):
    """Standard input as an MCP client gives it: a pipe, not a terminal."""

    def isatty(self) -> bool:
        """Report a pipe."""
        return False


@dataclass
class _Transport:
    """A transport that records whether it was run instead of serving."""

    runs: list[str] = field(default_factory=list)

    def run(self, *, transport: str, **options: object) -> None:
        """Record the transport the server would have served."""
        del options
        self.runs.append(transport)


@dataclass
class _Resources:
    """Access resources over the canary store that connect nothing."""

    service: AccessService

    async def start(self) -> None:
        """Check nothing: there is no login to check."""

    async def aclose(self) -> None:
        """Close nothing: there is no pool."""


@dataclass
class _Launch:
    """The canary store, and every access service the launch composed over it.

    Attributes:
        canary: The canary store, its keys and its clock.
        services: Each access service built, in order.
    """

    canary: CanaryAccess
    services: list[AccessService] = field(default_factory=list)


class _Runtime:
    """A reader runtime that connects no backend and shares the canary access service."""

    invoker = None
    config_provider = None
    tenant_directory = None

    def __init__(self, access: AccessService) -> None:
        self.access = access
        self.references = KnowledgeReferenceStore()

    async def start(self) -> None:
        """Connect nothing."""

    async def aclose(self) -> None:
        """Close nothing."""


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Launch:
    """Launch from an empty directory, where each access composition is a new canary service."""
    monkeypatch.chdir(tmp_path)
    for name in _LAUNCH_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HARBORRAG_MCP_BEARER_TOKEN", OWNER_TOKEN)
    state = _Launch(canary=canary_access())

    def open_access_resources(settings: RuntimeSettings) -> _Resources:
        del settings
        service = AccessService(
            state.canary.store,
            AccessServiceOptions(environment=KEY_ENVIRONMENT),
            clock=state.canary.clock.wall,
            monotonic=state.canary.clock.monotonic,
        )
        state.services.append(service)
        return _Resources(service)

    monkeypatch.setattr(access_composition, "open_access_resources", open_access_resources)
    return state


@pytest.fixture
def restored_environment() -> Iterator[None]:
    """Put back the process environment, which ``--env-file`` loading writes to directly."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> _Transport:
    """Replace the reader transport with one that records a run instead of serving.

    Process logging and telemetry stay unconfigured, because a log handler bound to this
    test's captured stderr would outlive the test and write to a closed stream.
    """
    recorded = _Transport()
    monkeypatch.setattr(cli, "create_mcp_server", lambda **kwargs: recorded)
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.setattr(cli, "configure_telemetry_export", lambda service: False)
    monkeypatch.setattr(cli.sys, "stdin", _PipedInput())
    return recorded


def _http_arguments() -> argparse.Namespace:
    """The HTTP bind arguments ``_http_auth`` reads, for a loopback server."""
    return argparse.Namespace(host="127.0.0.1", port=8010, path="/mcp", allowed_hosts=())


def _compose_arguments(transport: str, tmp_path: Path) -> argparse.Namespace:
    """The arguments ``_compose_server`` reads, for the packaged configuration."""
    arguments = _http_arguments()
    arguments.transport = transport
    arguments.config = str(PACKAGED_CONFIG)
    arguments.audit_path = tmp_path / "audit.jsonl"
    return arguments


def test_stdio_without_api_key_refuses_to_start(
    launch: _Launch, transport: _Transport, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stdio server with no key in its environment refuses to start and names the variable.

    Kills: stdio starting without identity.
    """
    with pytest.raises(SystemExit) as exited:
        cli.main([])

    assert exited.value.code == 2
    assert API_KEY_VARIABLE in capsys.readouterr().err
    assert transport.runs == []
    assert launch.canary.store.calls["load_key"] == 0


def test_stdio_malformed_api_key_is_refused_without_echoing_it(
    launch: _Launch,
    transport: _Transport,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A value that is not a HarborRAG key refuses the start, and the error never quotes it.

    Kills: an error message that quotes the key (SEC-2).
    """
    monkeypatch.setenv(API_KEY_VARIABLE, MALFORMED_KEY)

    with pytest.raises(SystemExit) as exited:
        cli.main([])

    error = capsys.readouterr().err
    assert exited.value.code == 2
    assert API_KEY_VARIABLE in error
    assert MALFORMED_KEY not in error
    assert "not-a-key-secret" not in error
    assert transport.runs == []
    assert launch.canary.store.calls["load_key"] == 0


@pytest.mark.asyncio
async def test_stdio_resolves_the_key_on_every_call(
    launch: _Launch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stdio caller resolves its key on each call, so a revocation applies within 60 s.

    Kills: the key resolved once at start.
    """
    canary = launch.canary
    monkeypatch.setenv(API_KEY_VARIABLE, canary.keys[HR_USER])
    callers = cli._stdio_caller(argparse.ArgumentParser(), canary.service, KEY_ENVIRONMENT)

    first = await callers()
    canary.store.revoke_key(HR_USER, at=canary.clock.wall())
    canary.clock.advance(PAST_CACHE_TTL)

    assert first.key_id == canary.store.key_id(HR_USER)
    with pytest.raises(HarborAuthError):
        await callers()
    assert canary.store.calls["load_key"] == 2


def test_stdio_key_for_another_environment_is_refused_without_echoing_it(
    launch: _Launch,
    transport: _Transport,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A key issued for another environment stops the start, naming both environments.

    The error names the variable and the two environments, and never quotes the key.

    Kills: the environment comparison dropped from ``_stdio_caller``, which starts a stdio
    server whose every call then fails as ``unauthenticated``.
    """
    other_key = generate_key(OTHER_ENVIRONMENT).raw_key
    monkeypatch.setenv(API_KEY_VARIABLE, other_key)

    with pytest.raises(SystemExit) as exited:
        cli.main([])

    error = capsys.readouterr().err
    assert exited.value.code == 2
    assert API_KEY_VARIABLE in error
    assert OTHER_ENVIRONMENT in error
    assert KEY_ENVIRONMENT in error
    assert other_key not in error
    assert other_key.partition(".")[2] not in error
    assert transport.runs == []
    assert launch.canary.store.calls["load_key"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected"),
    [("outage", UNAVAILABLE_TEXT), ("revoked", UNAUTHENTICATED_TEXT)],
)
async def test_stdio_refuses_a_call_after_an_outage_or_a_revocation(
    launch: _Launch, monkeypatch: pytest.MonkeyPatch, failure: str, expected: str
) -> None:
    """Once the cached caller expires, an outage answers unavailable and a revocation 401.

    The stdio caller source runs through the in-memory MCP client, as a stdio client
    reaches the registry, and the probe tool runs only for the first call.

    Kills: ``key_caller`` serving the last good caller while the permission store is down,
    which lets a key revoked during the outage keep reading, and a stdio refusal masked as
    an unexpected error.
    """
    canary = launch.canary
    monkeypatch.setenv(API_KEY_VARIABLE, canary.keys[HR_USER])
    recording = RecordingTool()
    registry = McpServer(tools=[recording], audit=McpAuditLog(), access=canary.service)
    server = create_mcp_server(
        registry=registry,
        callers=cli._stdio_caller(argparse.ArgumentParser(), canary.service, KEY_ENVIRONMENT),
        allow_unauthenticated_local=True,
    )

    async with fastmcp.Client(server) as client:
        await client.call_tool(RECORDING_PROBE, {})
        if failure == "outage":
            canary.store.fail = True
        else:
            canary.store.revoke_key(HR_USER, at=canary.clock.wall())
        canary.clock.advance(PAST_CACHE_TTL)
        with pytest.raises(ToolError) as raised:
            await client.call_tool(RECORDING_PROBE, {})

    assert str(raised.value) == expected
    assert len(recording.contexts) == 1
    assert canary.store.calls["load_key"] == 2


@pytest.mark.parametrize("value", ["postgres", " postgres "])
def test_postgres_key_store_is_still_accepted_at_start(
    launch: _Launch, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """``HARBORRAG_MCP_KEY_STORE=postgres`` is the one value a 2.0 deployment may keep.

    Kills: a refusal of every value of the variable, which would stop each deployment that
    still sets it to ``postgres``.
    """
    del launch
    monkeypatch.setenv("HARBORRAG_MCP_KEY_STORE", value)

    cli._refuse_removed_settings(argparse.ArgumentParser())


@pytest.mark.parametrize(
    ("exported", "named"),
    [
        ("harborrag_mcp_key_store", "HARBORRAG_MCP_KEY_STORE"),
        ("Harborrag_Mcp_Key_Store", "HARBORRAG_MCP_KEY_STORE"),
        ("harborrag_mcp_reader_tenant_id", "HARBORRAG_MCP_READER_TENANT_ID"),
        ("Harborrag_Mcp_Reader_Tenant_Id", "HARBORRAG_MCP_READER_TENANT_ID"),
    ],
)
def test_removed_setting_in_any_case_is_refused_at_start(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exported: str,
    named: str,
) -> None:
    """A removed setting stops the start in any case, named as the documentation spells it.

    ``HARBORRAG_MCP_KEY_STORE=postgres`` beside another spelling does not hide it.

    Kills: an exact-case lookup, which starts without a word on a setting the operator
    believes still applies; a lookup that keeps one of two spellings.
    """
    monkeypatch.setenv(exported, "file")
    monkeypatch.setenv("HARBORRAG_MCP_KEY_STORE", "postgres")

    with pytest.raises(SystemExit) as exited:
        cli._refuse_removed_settings(argparse.ArgumentParser())

    assert exited.value.code == 2
    assert named in capsys.readouterr().err


def test_yaml_key_store_is_refused_at_start(
    launch: _Launch,
    transport: _Transport,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The removed key file store stops the start with an error that names its variable.

    Kills: a silent fallback to the removed store.
    """
    monkeypatch.setenv("HARBORRAG_MCP_KEY_STORE", "file")
    monkeypatch.setenv("HARBORRAG_MCP_AUTH_MODE", "api_key")

    with pytest.raises(SystemExit) as exited:
        cli.main(["--transport", "http"])

    assert exited.value.code == 2
    assert "HARBORRAG_MCP_KEY_STORE" in capsys.readouterr().err
    assert transport.runs == []
    assert launch.services == []


def test_reader_tenant_binding_is_refused_at_start(
    launch: _Launch,
    transport: _Transport,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A tenant binding for the owner token stops the start with an error naming it.

    Kills: the owner token silently starting again with a tenant binding an operator
    believes still applies.
    """
    monkeypatch.setenv("HARBORRAG_MCP_READER_TENANT_ID", "demo")

    with pytest.raises(SystemExit) as exited:
        cli.main(["--transport", "http"])

    assert exited.value.code == 2
    assert "HARBORRAG_MCP_READER_TENANT_ID" in capsys.readouterr().err
    assert transport.runs == []
    assert launch.services == []


@pytest.mark.parametrize(
    "exported",
    [
        "HARBORRAG_CORPUS_ACCESS_MODE",
        "HARBORRAG_CORPUS_SHARED_TENANT_ID",
        pytest.param("harborrag_corpus_shared_tenant_id", id="lowercase"),
    ],
)
def test_mcp_check_refuses_a_removed_access_setting(
    launch: _Launch,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exported: str,
) -> None:
    """A removed shared-tenant access variable, in any case, fails ``--check`` naming it.

    ``--check`` builds no settings, so only the launch refusal can stop it.

    Kills: a refusal left to the server's settings alone, or placed after the ``--check``
    return, so ``--check`` passes with the variable set; an exact-case match; a refusal
    that echoes the value.
    """
    monkeypatch.setenv(exported, LEAKED_VALUE)

    with pytest.raises(SystemExit) as exited:
        cli.main(["--check"])

    error = capsys.readouterr().err
    assert exited.value.code == 2
    assert exported.upper() in error
    assert LEAKED_VALUE not in error
    assert launch.services == []


@pytest.mark.usefixtures("restored_environment")
def test_mcp_check_refuses_a_removed_access_setting_from_an_env_file(
    launch: _Launch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A removed variable set only in an ``--env-file`` fails ``--check`` naming it.

    Kills: a refusal placed before the env files are loaded, which an installed server's
    ``--env-file`` or a checkout's ``env/.env.mcp`` then gets past.
    """
    env_file = tmp_path / "reader.env"
    env_file.write_text(f"HARBORRAG_CORPUS_SHARED_TENANT_ID={LEAKED_VALUE}\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exited:
        cli.main(["--check", "--env-file", str(env_file)])

    error = capsys.readouterr().err
    assert exited.value.code == 2
    assert "HARBORRAG_CORPUS_SHARED_TENANT_ID" in error
    assert LEAKED_VALUE not in error
    assert launch.services == []


@pytest.mark.parametrize(
    "name", ["HARBORRAG_CORPUS_ACCESS_MODE", "HARBORRAG_CORPUS_SHARED_TENANT_ID"]
)
def test_mcp_start_refuses_a_removed_access_setting(
    launch: _Launch,
    transport: _Transport,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    """A removed shared-tenant access variable stops the server with exit status 2, naming it.

    Kills: a server start that opens its runtime before the launch refusal; a refusal that
    echoes the value.
    """
    monkeypatch.setenv(name, LEAKED_VALUE)

    with pytest.raises(SystemExit) as exited:
        cli.main(["--transport", "http"])

    error = capsys.readouterr().err
    assert exited.value.code == 2
    assert name in error
    assert LEAKED_VALUE not in error
    assert transport.runs == []
    assert launch.services == []


@pytest.mark.parametrize(
    "name", ["HARBORRAG_CORPUS_ACCESS_MODE", "HARBORRAG_CORPUS_SHARED_TENANT_ID"]
)
def test_mcp_preflight_refuses_a_removed_access_setting(
    launch: _Launch,
    transport: _Transport,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    """A removed shared-tenant access variable stops ``--http --preflight`` with status 2.

    ``mcp.sh --http`` runs this preflight before it starts the server. The error names the
    variable, not its value.

    Kills: a refusal placed below the preflight branch, where the preflight reports a
    failed start with status 1 instead; a refusal that echoes the value.
    """
    monkeypatch.setenv(name, LEAKED_VALUE)

    with pytest.raises(SystemExit) as exited:
        cli.main(["--http", "--preflight"])

    error = capsys.readouterr().err
    assert exited.value.code == 2
    assert name in error
    assert LEAKED_VALUE not in error
    assert transport.runs == []
    assert launch.services == []


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["local", "api_key"])
async def test_both_auth_modes_accept_harborrag_keys(
    launch: _Launch, monkeypatch: pytest.MonkeyPatch, auth_mode: str
) -> None:
    """Both modes resolve a HarborRAG key to its caller; the owner token has no caller.

    Kills: ``local`` mode serving only the owner token, which would leave no data path at
    all, or the owner token given a caller.
    """
    canary = launch.canary
    monkeypatch.setenv("HARBORRAG_MCP_AUTH_MODE", auth_mode)
    monkeypatch.setenv("HARBORRAG_MCP_ALLOW_OWNER_TOKEN", "true")
    verifier = cli._http_auth(
        argparse.ArgumentParser(), _http_arguments(), RuntimeSettings(), canary.service
    )

    key_token = await verifier.verify_token(canary.keys[HR_USER])
    owner_token = await verifier.verify_token(OWNER_TOKEN)

    assert isinstance(key_token, KeyAccessToken)
    assert caller_of_token(key_token).key_id == canary.store.key_id(HR_USER)
    assert owner_token is not None
    assert not isinstance(owner_token, KeyAccessToken)
    assert owner_token.claims["role"] == "owner"
    with pytest.raises(HarborAuthError):
        caller_of_token(owner_token)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_name", ["http", "stdio"])
async def test_compose_shares_one_access_service(
    launch: _Launch, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, transport_name: str
) -> None:
    """The runtime, the registry and the transport's caller source share one access service.

    The key is resolved once by the transport, through the verifier on HTTP or the stdio
    caller, and then again through the registry's service: the second lookup is a cache hit.

    Kills: two caches in one process.
    """
    canary = launch.canary
    raw_key = canary.keys[HR_USER]
    monkeypatch.setenv(API_KEY_VARIABLE, raw_key)
    built: dict[str, object] = {}

    def factory(**kwargs: object) -> object:
        built.update(kwargs)
        return object()

    server = cli._compose_server(
        argparse.ArgumentParser(), _compose_arguments(transport_name, tmp_path), factory
    )
    runtime = built["runtime"]
    assert isinstance(runtime, readers.ReaderApplication)
    try:
        if transport_name == "http":
            assert server.auth is not None
            token = await server.auth.verify_token(raw_key)
            transport_caller = caller_of_token(token)
        else:
            callers = built["callers"]
            assert callable(callers)
            transport_caller = await callers()
        assert server.registry.access is not None
        registry_caller = await server.registry.access.context_for_key(raw_key)
    finally:
        await runtime.aclose()

    assert launch.services == [runtime.access]
    assert server.registry.access is runtime.access
    assert transport_caller == registry_caller
    assert canary.store.calls["load_key"] == 1


@pytest.fixture
def preflight_runtime(launch: _Launch, monkeypatch: pytest.MonkeyPatch) -> _Runtime:
    """A preflight runtime that connects nothing and reads permissions from the canary."""
    runtime = _Runtime(launch.canary.service)
    monkeypatch.setattr(readers, "open_reader_application", lambda settings: runtime)
    return runtime


def test_preflight_passes_when_an_unknown_key_is_rejected(
    launch: _Launch, preflight_runtime: _Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    """The preflight reads the permission store once and takes the expected refusal as a pass.

    Kills: a probe that treats the expected rejection as a failure, and no probe at all in
    ``local`` mode, where the checkout launcher runs.
    """
    del preflight_runtime

    assert cli.main(["--http", "--preflight"]) == 0

    assert "preflight passed" in capsys.readouterr().err
    assert launch.canary.store.calls["load_key"] == 1


def test_preflight_reports_unreadable_permissions(
    launch: _Launch, preflight_runtime: _Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    """A permission store the access login cannot read fails the preflight in one line.

    Kills: a probe that swallows the outage.
    """
    del preflight_runtime
    launch.canary.store.fail = True

    assert cli.main(["--http", "--preflight"]) == 1

    lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "HarborAuthorizationUnavailableError" in lines[0]
    assert launch.canary.store.calls["load_key"] == 1
