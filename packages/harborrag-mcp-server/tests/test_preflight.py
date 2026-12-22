"""The preflight runs the server's own start-up once and reports a failure in one line."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from io import StringIO
from pathlib import Path

import pytest
from acl_support import CanaryAccess, canary_access
from pydantic import BaseModel, ValidationError, field_validator

import harborrag_mcp_server.__main__ as cli
from harborrag_engine.security import AccessService
from harborrag_engine.tools.references import KnowledgeReferenceStore
from harborrag_mcp_server.preflight import describe_startup_failure
from harborrag_mcp_server.server import McpServer
from harborrag_runtime.config.settings import RuntimeSettings

pytestmark = pytest.mark.unit

_REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
TOKEN = "local-test-token-that-is-at-least-32-bytes"
_MODEL_VARIABLES = (
    "HARBORRAG_CHAT_MODEL",
    "HARBORRAG_CHAT_API_KEY",
    "HARBORRAG_EMBED_MODEL",
    "HARBORRAG_EMBED_API_KEY",
)


class _Runtime:
    """A reader runtime that records its lifecycle instead of connecting backends.

    Args:
        access: The access service the composed server shares.

    Attributes:
        invoker: No invoker, so the registry builds its own catalog.
        config_provider: No tenant-level settings.
        tenant_directory: No tenant directory.
    """

    invoker = None
    config_provider = None
    tenant_directory = None

    def __init__(self, access: AccessService) -> None:
        self.access = access
        self.references = KnowledgeReferenceStore()
        self.started = False
        self.closed = False

    async def start(self) -> None:
        """Record the start."""
        self.started = True

    async def aclose(self) -> None:
        """Record the close."""
        self.closed = True


@pytest.fixture
def canary() -> CanaryAccess:
    """The canary permission store and the access service over it."""
    return canary_access()


@pytest.fixture(autouse=True)
def _launch_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, canary: CanaryAccess
) -> None:
    """Start every test from an empty directory with the default local auth mode.

    A stdio preflight composes the stdio server, so a well-formed key is set for it.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HARBORRAG_MCP_BEARER_TOKEN", TOKEN)
    monkeypatch.setenv("HARBORRAG_MCP_API_KEY", canary.keys["hr.user"])
    for name in ("HARBORRAG_MCP_AUTH_MODE", "HARBORRAG_MCP_KEY_STORE", "HARBORRAG_MCP_CONFIG_PATH"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch, canary: CanaryAccess) -> _Runtime:
    """Compose the server over a runtime that connects nothing."""
    import harborrag_runtime.composition.readers as readers

    fake = _Runtime(canary.service)
    monkeypatch.setattr(readers, "open_reader_application", lambda settings: fake)
    return fake


def _error_lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    """Return the non-blank lines written to standard error."""
    return [line for line in capsys.readouterr().err.splitlines() if line.strip()]


def test_preflight_passes_after_starting_and_stopping_the_runtime(
    runtime: _Runtime, capsys: pytest.CaptureFixture[str]
) -> None:
    """A preflight that starts and stops the runtime passes and prints nothing on stdout."""
    assert cli.main(["--http", "--preflight"]) == 0

    captured = capsys.readouterr()
    assert (runtime.started, runtime.closed) == (True, True)
    assert captured.out == ""
    assert "preflight passed" in captured.err


@pytest.fixture
def _served(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a test serve: stdin is a pipe, and the process's logging and telemetry stay as is."""
    monkeypatch.setattr("sys.stdin", StringIO())
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.setattr(cli, "configure_telemetry_export", lambda service: None)


@pytest.mark.acl
@pytest.mark.usefixtures("_served")
@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_serving_without_the_access_url_ends_in_the_line_the_preflight_prints(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], transport: str
) -> None:
    """Outside dev a server with no access login stops with one line that names the setting.

    Kills: serving left without the preflight's error handling, which ends in a traceback.
    """
    monkeypatch.setenv("HARBORRAG_ENV", "staging")
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", "postgresql+asyncpg://mcp@127.0.0.1:1/harbor")
    monkeypatch.delenv("HARBORRAG_ACCESS_DB_URL", raising=False)
    assert cli.main(["--transport", transport, "--preflight"]) == 1
    (preflight,) = _error_lines(capsys)

    with pytest.raises(SystemExit) as exited:
        cli.main(["--transport", transport])

    assert exited.value.code == 2
    reported = _error_lines(capsys)[-1]
    assert "HARBORRAG_ACCESS_DB_URL is required" in reported
    assert reported.partition("error: ")[2] == preflight.partition("failed: ")[2]


@pytest.mark.usefixtures("_served", "runtime")
def test_serving_with_a_missing_tool_configuration_names_it_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tool configuration that cannot be used stops the server with its reason.

    Kills: only the settings' own errors reported, while a wrong ``--config`` still ends in
    a traceback.
    """
    missing = tmp_path / "missing.yaml"

    with pytest.raises(SystemExit) as exited:
        cli.main(["--http", "--config", str(missing)])

    assert exited.value.code == 2
    assert _error_lines(capsys)[-1].endswith(f"MCP configuration does not exist: {missing}")


type _Command = Callable[[list[str]], int]
"""An entry point: ``main`` or ``ui_main``."""


@pytest.fixture
def refused_start(
    _served: None, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> Callable[..., tuple[str, str]]:
    """Run the preflight, then the start, of a command line that both refuse.

    The function takes the entry point and its arguments. It returns the one reason both runs
    gave, and everything they printed or logged, debug records included.
    """

    def refuse(command: _Command, *arguments: str) -> tuple[str, str]:
        with caplog.at_level(logging.DEBUG):
            assert command([*arguments, "--preflight"]) == 1
            preflight = capsys.readouterr()
            with pytest.raises(SystemExit) as exited:
                command([*arguments])
        served = capsys.readouterr()

        assert exited.value.code == 2
        (failed,) = [line for line in preflight.err.splitlines() if line.strip()]
        reason = served.err.splitlines()[-1].partition("error: ")[2]
        assert reason == failed.partition("failed: ")[2]
        printed = preflight.out + preflight.err + served.out + served.err
        assert "Traceback" not in printed
        return reason, printed + caplog.text

    return refuse


@pytest.fixture(params=["harborrag-mcp", "harborrag-mcp-ui"])
def command(request: pytest.FixtureRequest) -> _Command:
    """Each entry point; the Explorer's is skipped without the ``ui`` extra."""
    if request.param == "harborrag-mcp":
        return cli.main
    pytest.importorskip("prefab_ui")
    return cli.ui_main


@pytest.mark.acl
@pytest.mark.parametrize("variable", ["HARBORRAG_CONTROL_DB_URL", "HARBORRAG_ACCESS_DB_URL"])
@pytest.mark.parametrize(
    "url",
    [
        pytest.param(
            "postgresql+asyncpg://mcp:sentinel-a@b:sentinel-c/sentinel-d@127.0.0.1:1/harbor",
            id="unencoded_password",
        ),
        pytest.param("postgresql+asyncpg//mcp:sentinel@127.0.0.1:1/harbor", id="unparsable"),
        pytest.param("postgresql://mcp:sentinel@127.0.0.1:1/harbor", id="no_async_driver"),
        pytest.param("postgresql+foo://mcp:sentinel@127.0.0.1:1/harbor", id="unknown_driver"),
        pytest.param("postgres://mcp:sentinel@127.0.0.1:1/harbor", id="unknown_database"),
    ],
)
def test_a_database_url_no_server_can_use_is_named_and_never_quoted(
    command: _Command,
    variable: str,
    url: str,
    refused_start: Callable[..., tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A database URL no engine can be built from ends both runs with its variable's name.

    Kills: SQLAlchemy's or the driver's own error reaching the operator, which ends the start
    in a traceback, or prints the part of the password it took for a port. Also kills a URL
    of an unknown scheme passed over as if it were SQLite.
    """
    usable = "postgresql+asyncpg://mcp@127.0.0.1:1/harbor"
    monkeypatch.setenv("HARBORRAG_ENV", "staging")
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", usable)
    monkeypatch.setenv("HARBORRAG_ACCESS_DB_URL", usable)
    monkeypatch.setenv(variable, url)

    reason, output = refused_start(command, "--http")

    assert reason.startswith(f"HarborConfigurationError: {variable} ")
    assert "sentinel" not in output


@pytest.mark.usefixtures("runtime")
def test_an_explorer_with_every_tool_disabled_ends_the_start_in_one_line(
    tmp_path: Path, refused_start: Callable[..., tuple[str, str]]
) -> None:
    """The Explorer server with no tool left to serve names the configuration, not a traceback.

    Kills: the refusal raised as a type the start does not report.
    """
    pytest.importorskip("prefab_ui")
    configuration = tmp_path / "disabled.yaml"
    names = [spec.name for spec in McpServer().list_tools()]
    configuration.write_text(
        "tools:\n" + "".join(f"  {name}:\n    enabled: false\n" for name in names),
        encoding="utf-8",
    )

    reason, _ = refused_start(cli.ui_main, "--http", "--config", str(configuration))

    assert "every reader tool the Explorer uses is disabled" in reason


def test_preflight_names_the_model_variable_the_configuration_needs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A model variable the configuration needs and the environment lacks is named."""
    for name in _MODEL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(
        "HARBORRAG_MODEL_CONFIG_PATH", str(_REPOSITORY_ROOT / "config/models/models.yaml")
    )

    assert cli.main(["--http", "--preflight"]) == 1

    lines = _error_lines(capsys)
    assert len(lines) == 1
    assert re.search(r"preflight failed: .*environment variable HARBORRAG_\w+ is not set", lines[0])


@pytest.mark.acl
def test_preflight_reports_an_unreachable_key_store(
    runtime: _Runtime,
    canary: CanaryAccess,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A permission store the access login cannot read fails the preflight in ``api_key`` mode.

    Kills: a probe that swallows the outage, so the first call is the first to find it.
    """
    canary.store.fail = True
    monkeypatch.setenv("HARBORRAG_MCP_AUTH_MODE", "api_key")
    monkeypatch.delenv("HARBORRAG_MCP_BEARER_TOKEN")

    assert cli.main(["--http", "--preflight"]) == 1

    lines = _error_lines(capsys)
    assert len(lines) == 1
    assert "HarborAuthorizationUnavailableError" in lines[0]
    assert canary.store.calls["load_key"] == 1
    assert runtime.closed


def test_preflight_reports_a_missing_tool_configuration(
    runtime: _Runtime, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tool configuration file that does not exist fails before the runtime starts."""
    assert cli.main(["--preflight", "--config", str(tmp_path / "absent.yaml")]) == 1

    lines = _error_lines(capsys)
    assert len(lines) == 1
    assert "MCP configuration does not exist" in lines[0]
    assert not runtime.started


def test_startup_failure_description_leaves_setting_values_out() -> None:
    """A settings validation error is described by field, without the rejected value."""

    class _Settings(BaseModel):
        """Settings with one integer field."""

        port: int

    with pytest.raises(ValidationError) as caught:
        _Settings(port="not-a-port-value")  # type: ignore[arg-type]  # the invalid input under test

    description = describe_startup_failure(caught.value)

    assert "port" in description
    assert "not-a-port-value" not in description
    assert "\n" not in description


class _EchoingSettings(BaseModel):
    """Settings whose validator repeats what it rejects, as a careless one might."""

    endpoint: str

    @field_validator("endpoint")
    @classmethod
    def _reachable(cls, value: str) -> str:
        """Refuse every endpoint, quoting all or part of it."""
        if value.startswith("whole:"):
            raise ValueError(f"cannot reach {value}")
        host = value.partition("@")[2].partition(":")[0]
        raise ValueError(f"cannot reach host {host}")


@pytest.mark.parametrize(
    ("endpoint", "repeated"),
    [
        ("whole:endpoint-canary.internal:6379", "endpoint-canary"),
        ("reader@cache-canary.internal:6379", "cache-canary.internal"),
    ],
)
def test_startup_failure_description_drops_a_validator_message_that_repeats_the_value(
    endpoint: str, repeated: str
) -> None:
    """A validator message that repeats part of the rejected value is replaced by its type."""
    with pytest.raises(ValidationError) as caught:
        _EchoingSettings(endpoint=endpoint)

    description = describe_startup_failure(caught.value)

    assert repeated not in description
    assert "endpoint" in description
    assert "value_error" in description


def test_startup_failure_description_keeps_a_validator_message_that_repeats_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A validator message that quotes nothing it rejected is kept."""
    for name in [name for name in os.environ if name.startswith("HARBORRAG_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HARBORRAG_ENV", "prod")
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", "sqlite+aiosqlite:///./canary-control.db")

    with pytest.raises(ValidationError) as caught:
        RuntimeSettings()

    description = describe_startup_failure(caught.value)

    assert "HARBORRAG_CONTROL_DB_URL must use a production database" in description
    assert "canary-control" not in description


def test_startup_failure_description_keeps_a_multi_line_cause_on_one_line() -> None:
    """A message that spans several lines is joined onto one line."""
    unreachable_backend = RuntimeError(
        "<AioRpcError of RPC that terminated with:\n"
        "\tstatus = StatusCode.UNAVAILABLE\n"
        '\tdetails = "failed to connect to all addresses"\n'
        ">"
    )

    description = describe_startup_failure(unreachable_backend)

    assert "\n" not in description
    assert "StatusCode.UNAVAILABLE" in description
    assert "failed to connect to all addresses" in description
