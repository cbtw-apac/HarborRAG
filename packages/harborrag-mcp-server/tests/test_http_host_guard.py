"""The HTTP server answers only requests addressed to a host name it was told to serve."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from acl_support import (
    CANONICAL_BODY,
    CANONICAL_CHALLENGE,
    INITIALIZE_REQUEST,
    MCP_PATH,
    MCP_REQUEST_HEADERS,
)

import harborrag_mcp_server.__main__ as cli
from harborrag_mcp_server.server.http import (
    parse_allowed_hosts,
    require_acknowledged_bind,
    served_origins,
    validate_http_bind,
)

pytestmark = pytest.mark.blackbox

TOKEN = "local-test-token-that-is-at-least-32-bytes"
_STARTUP_TIMEOUT_SECONDS = 60.0
_LAUNCH_VARIABLES = (
    "HARBORRAG_MCP_AUTH_MODE",
    "HARBORRAG_MCP_ALLOWED_HOSTS",
    "HARBORRAG_MCP_ALLOW_INSECURE_BIND",
    "HARBORRAG_ENV",
)

_SERVE_WITHOUT_BACKENDS = """
import sys

import harborrag_runtime.composition.readers as readers
from harborrag_core.base import utc_now
from harborrag_core.security.canary_corpus import CANARY_CORPUS
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import AccessService, AccessServiceOptions
from harborrag_engine.tools.references import KnowledgeReferenceStore

store, _ = InMemoryAccessStore.from_corpus(CANARY_CORPUS, environment="dev", issued_at=utc_now())


class Runtime:
    invoker = None
    config_provider = None
    tenant_directory = None
    references = KnowledgeReferenceStore()
    access = AccessService(store, AccessServiceOptions(environment="dev"))

    async def start(self):
        pass

    async def aclose(self):
        pass


readers.open_reader_application = lambda settings: Runtime()
from harborrag_mcp_server.__main__ import main

raise SystemExit(main(["--http", *sys.argv[1:]]))
"""
"""The real entry point over a runtime that connects no backend and reads canary permissions."""


def _free_loopback_port() -> int:
    """Return a loopback port nothing listens on."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_until_healthy(base_url: str, server: subprocess.Popen[str]) -> None:
    """Wait until the server answers its health route, or fail if it exits first."""
    deadline = time.monotonic() + _STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise AssertionError(
                f"server exited early: {server.stderr.read() if server.stderr else ''}"
            )
        try:
            if httpx.get(f"{base_url}/healthz", timeout=1.0).status_code == httpx.codes.OK:
                return
        except httpx.TransportError:
            time.sleep(0.1)
    raise AssertionError("server did not become healthy in time")


@contextmanager
def _serving(tmp_path: Path, *arguments: str, **settings: str) -> Iterator[int]:
    """Run the real entry point without backends and yield the port it listens on."""
    port = _free_loopback_port()
    inherited = {name: value for name, value in os.environ.items() if name not in _LAUNCH_VARIABLES}
    server = subprocess.Popen(  # noqa: S603 - the interpreter running these tests, on a fixed script
        [sys.executable, "-c", _SERVE_WITHOUT_BACKENDS, "--port", str(port), *arguments],
        cwd=tmp_path,
        env={
            **inherited,
            "HARBORRAG_MCP_BEARER_TOKEN": TOKEN,
            "HARBORRAG_MCP_AUDIT_PATH": str(tmp_path / "audit.jsonl"),
            **settings,
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_until_healthy(f"http://127.0.0.1:{port}", server)
        yield port
    finally:
        server.terminate()
        server.wait(timeout=30)


@pytest.fixture(autouse=True)
def _default_launch_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Launch from an empty directory with the owner token and no other launch setting."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HARBORRAG_MCP_BEARER_TOKEN", TOKEN)
    for name in _LAUNCH_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def test_http_server_refuses_requests_addressed_to_another_host(tmp_path: Path) -> None:
    """A loopback server answers its own host names and refuses any other host or origin."""
    with _serving(tmp_path) as port:
        health = f"http://127.0.0.1:{port}/healthz"
        by_address = httpx.get(health)
        by_localhost_name = httpx.get(health, headers={"Host": f"localhost:{port}"})
        by_other_host = httpx.get(health, headers={"Host": "attacker.example"})
        from_other_origin = httpx.get(health, headers={"Origin": "http://attacker.example"})

    assert by_address.status_code == httpx.codes.OK
    assert by_localhost_name.status_code == httpx.codes.OK
    assert by_other_host.status_code == httpx.codes.MISDIRECTED_REQUEST
    assert from_other_origin.status_code == httpx.codes.FORBIDDEN


def test_server_bound_to_every_interface_still_answers_only_its_named_hosts(
    tmp_path: Path,
) -> None:
    """A server bound to every interface still answers only the host names it lists."""
    with _serving(
        tmp_path,
        "--host",
        "0.0.0.0",
        HARBORRAG_MCP_ALLOWED_HOSTS="127.0.0.1,localhost",
        HARBORRAG_MCP_ALLOW_INSECURE_BIND="true",
    ) as port:
        health = f"http://127.0.0.1:{port}/healthz"
        by_published_address = httpx.get(health)
        by_service_name = httpx.get(health, headers={"Host": f"mcp:{port}"})
        by_other_host = httpx.get(health, headers={"Host": "attacker.example"})

    assert by_published_address.status_code == httpx.codes.OK
    assert by_service_name.status_code == httpx.codes.MISDIRECTED_REQUEST
    assert by_other_host.status_code == httpx.codes.MISDIRECTED_REQUEST


def test_binding_outside_loopback_needs_named_hosts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bind beyond loopback needs the host names it may be reached under."""
    with pytest.raises(ValueError, match="HARBORRAG_MCP_ALLOWED_HOSTS"):
        validate_http_bind(host="0.0.0.0", port=8010, path="/mcp")
    validate_http_bind(host="0.0.0.0", port=8010, path="/mcp", allowed_hosts=("127.0.0.1",))

    monkeypatch.setenv("HARBORRAG_MCP_ALLOW_INSECURE_BIND", "true")
    with pytest.raises(SystemExit, match="2"):
        cli.main(["--http", "--host", "0.0.0.0", "--preflight"])

    assert "HARBORRAG_MCP_ALLOWED_HOSTS" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("environment", "acknowledgement"),
    [("dev", None), ("dev", "false"), ("staging", "true"), ("prod", "true")],
)
def test_bind_beyond_loopback_needs_a_development_acknowledgement(
    environment: str, acknowledgement: str | None
) -> None:
    """A bind beyond loopback is refused outside dev, and in dev without the acknowledgement."""
    with pytest.raises(ValueError, match="HARBORRAG_MCP_ALLOW_INSECURE_BIND"):
        require_acknowledged_bind(
            "0.0.0.0", environment=environment, acknowledgement=acknowledgement
        )


def test_acknowledged_development_bind_and_every_loopback_bind_are_accepted() -> None:
    """An acknowledged dev bind and any loopback bind are accepted."""
    require_acknowledged_bind("0.0.0.0", environment="dev", acknowledgement=" True ")
    require_acknowledged_bind("127.0.0.1", environment="prod", acknowledgement=None)


def test_named_loopback_hosts_alone_do_not_open_a_network_bind(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Listing loopback host names does not stand in for the bind acknowledgement."""
    monkeypatch.setenv("HARBORRAG_MCP_ALLOWED_HOSTS", "localhost")

    with pytest.raises(SystemExit, match="2"):
        cli.main(["--http", "--host", "0.0.0.0", "--preflight"])

    assert "HARBORRAG_MCP_ALLOW_INSECURE_BIND" in capsys.readouterr().err


def test_static_owner_token_is_served_only_under_loopback_host_names(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``local`` mode refuses a remote host name and points at ``api_key`` mode."""
    monkeypatch.setenv("HARBORRAG_MCP_ALLOWED_HOSTS", "127.0.0.1,mcp.example.internal")

    with pytest.raises(SystemExit, match="2"):
        cli.main(["--http", "--preflight"])

    error = capsys.readouterr().err
    assert "mcp.example.internal" in error
    assert "api_key" in error


def test_key_authenticated_server_answers_a_named_remote_host(tmp_path: Path) -> None:
    """A server that verifies HarborRAG keys answers the remote host it was told to serve."""
    with _serving(
        tmp_path,
        HARBORRAG_MCP_AUTH_MODE="api_key",
        HARBORRAG_MCP_ALLOWED_HOSTS="mcp.example.internal",
    ) as port:
        health = f"http://127.0.0.1:{port}/healthz"
        proxied = {"Host": "mcp.example.internal"}
        by_proxy_name = httpx.get(health, headers=proxied)
        by_other_host = httpx.get(health, headers={"Host": "attacker.example"})
        from_its_https_page = httpx.get(
            health, headers={**proxied, "Origin": "https://mcp.example.internal"}
        )
        from_another_site = httpx.get(
            health, headers={**proxied, "Origin": "https://attacker.example"}
        )

    assert by_proxy_name.status_code == httpx.codes.OK
    assert by_other_host.status_code == httpx.codes.MISDIRECTED_REQUEST
    assert from_its_https_page.status_code == httpx.codes.OK
    assert from_another_site.status_code == httpx.codes.FORBIDDEN


@pytest.mark.acl
def test_launched_server_answers_a_missing_and_a_rejected_bearer_with_one_401(
    tmp_path: Path,
) -> None:
    """The real entry point answers no bearer and a bearer that is not a key alike on ``/mcp``.

    Both get the same status, ``WWW-Authenticate`` header, content type and body.

    Kills: the launched server built without the 401 normalizer, where FastMCP answers a
    missing bearer and a rejected one differently, so a caller can tell probing apart.
    """
    with _serving(tmp_path) as port:
        endpoint = f"http://127.0.0.1:{port}{MCP_PATH}"
        missing = httpx.post(endpoint, headers=MCP_REQUEST_HEADERS, json=INITIALIZE_REQUEST)
        rejected = httpx.post(
            endpoint,
            headers={**MCP_REQUEST_HEADERS, "Authorization": "Bearer not-a-key"},
            json=INITIALIZE_REQUEST,
        )

    for response in (missing, rejected):
        assert response.status_code == httpx.codes.UNAUTHORIZED
        assert response.headers["www-authenticate"] == CANONICAL_CHALLENGE
        assert response.json() == CANONICAL_BODY
    assert missing.headers["content-type"] == rejected.headers["content-type"]
    assert missing.content == rejected.content


def test_served_origins_cover_both_schemes_of_each_named_remote_host() -> None:
    """Each remote host name is served over both HTTP and HTTPS origins."""
    assert served_origins(("127.0.0.1", "mcp.example.internal", "edge.example.internal:8443")) == (
        "http://mcp.example.internal:*",
        "https://mcp.example.internal:*",
        "http://edge.example.internal:8443",
        "https://edge.example.internal:8443",
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ()),
        ("", ()),
        (" 127.0.0.1 , localhost ,", ("127.0.0.1", "localhost")),
        ("mcp.example.internal", ("mcp.example.internal",)),
    ],
)
def test_allowed_hosts_setting_is_a_comma_separated_list(
    value: str | None, expected: tuple[str, ...]
) -> None:
    """The allowed hosts setting is split on commas, with blanks dropped."""
    assert parse_allowed_hosts(value) == expected
