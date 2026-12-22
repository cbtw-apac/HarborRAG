"""Local authenticated HTTP presentation for the HarborRAG MCP server."""

from __future__ import annotations

import json
import logging
import re
import secrets
import traceback
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from pydantic import ValidationError

from harborrag_core.contracts.access import access_outcome
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborValidationError,
    TenantRequiredError,
)
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.security.access_rules import Action
from harborrag_engine.security.access_service import AccessRequest
from harborrag_engine.tools.access_arguments import named_tenant
from harborrag_mcp_server.configuration import (
    ConfigurationReadOnlyError,
    ConfigurationRevisionError,
    McpConfiguration,
    McpConfigurationStore,
)
from harborrag_mcp_server.server.access_refusals import refusal_status, refusal_text
from harborrag_mcp_server.server.callers import caller_of_token
from harborrag_mcp_server.server.http_auth import (
    ADMIN_SCOPE,
    authorize_administration,
    owner_only,
    reader_or_owner,
)
from harborrag_mcp_server.server.http_responses import (
    browser_security_headers,
    configuration_response,
    error_response,
)
from harborrag_mcp_server.server.request_limits import (
    CredentialLimiter,
    RequestLimits,
    limit_mcp_requests,
    limit_requests,
)
from harborrag_mcp_server.server.server import is_caller_correctable
from harborrag_runtime.observability.mcp_telemetry import UNKNOWN_TOOL

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from fastmcp.server.auth import TokenVerifier
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, Response

    from harborrag_core.schemas.ids import TenantId
    from harborrag_mcp_server.server.server import McpServer

logger = logging.getLogger("harborrag.mcp.server.http")

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_REQUIRED_SCOPE = "mcp:read"
_MAX_CONFIGURATION_REQUEST_BYTES = 1024 * 1024
_MAX_TOOL_REQUEST_BYTES = 128 * 1024
_NO_CALLER_MESSAGE = "tool calls need a HarborRAG key"
_STATUS_TEMPLATE = (Path(__file__).parent / "static" / "status.html").read_text(encoding="utf-8")
_PLACEHOLDER = re.compile(r"__MCP_(?:ENDPOINT|TOOLS|NONCE)__")


def validate_local_http_settings(
    *,
    host: str,
    port: int,
    path: str,
    bearer_token: str | None,
    allowed_hosts: Sequence[str] = (),
) -> str:
    """Validate the deliberately local-only development HTTP boundary."""
    validate_http_bind(host=host, port=port, path=path, allowed_hosts=allowed_hosts)
    return validate_bearer_token(bearer_token)


def validate_bearer_token(bearer_token: str | None) -> str:
    """Return the static owner token, refusing one too short to resist guessing."""
    token = (bearer_token or "").strip()
    if len(token.encode("utf-8")) < 32:
        raise ValueError("HARBORRAG_MCP_BEARER_TOKEN must contain at least 32 UTF-8 bytes")
    return token


def parse_allowed_hosts(value: str | None) -> tuple[str, ...]:
    """Split ``HARBORRAG_MCP_ALLOWED_HOSTS`` into the host names it lists."""
    return tuple(name.strip() for name in (value or "").split(",") if name.strip())


def require_loopback_host_names(allowed_hosts: Sequence[str]) -> None:
    """Keep the static owner token under host names only this machine uses.

    ``local`` mode always accepts the owner token, so it serves loopback names only.

    Args:
        allowed_hosts: The host names ``HARBORRAG_MCP_ALLOWED_HOSTS`` lists.

    Raises:
        ValueError: A listed host is not ``127.0.0.1``, ``localhost`` or ``::1``.
    """
    remote = sorted(set(allowed_hosts) - _LOCAL_HOSTS)
    if remote:
        raise ValueError(
            "HARBORRAG_MCP_ALLOWED_HOSTS may list only 127.0.0.1, localhost or ::1 in local "
            "mode, which always accepts the static owner token; set "
            f"HARBORRAG_MCP_AUTH_MODE=api_key to serve {', '.join(remote)}"
        )


def require_acknowledged_bind(host: str, *, environment: str, acknowledgement: str | None) -> None:
    """Refuse a bind beyond loopback that a development deployment has not acknowledged.

    Beyond loopback, tokens travel over plain HTTP to whoever can reach the port.
    The Host header check does not stop such a client, because the client sets
    that header itself. The acknowledgement is meant for a container whose runtime
    publishes the port on loopback only.

    Args:
        host: The address the server is asked to bind.
        environment: The deployment environment, ``dev``, ``staging`` or ``prod``.
        acknowledgement: The value of ``HARBORRAG_MCP_ALLOW_INSECURE_BIND``.

    Raises:
        ValueError: The host is not loopback and the bind is not acknowledged in ``dev``.
    """
    if host in _LOCAL_HOSTS:
        return
    if environment == "dev" and (acknowledgement or "").strip().lower() == "true":
        return
    raise ValueError(
        "MCP HTTP may bind beyond 127.0.0.1, localhost or ::1 only with HARBORRAG_ENV=dev "
        "and HARBORRAG_MCP_ALLOW_INSECURE_BIND=true, for a container whose port is published "
        "on loopback; beyond loopback, tokens are sent over plain HTTP"
    )


def served_origins(allowed_hosts: Sequence[str]) -> tuple[str, ...]:
    """Return the browser origins of the named hosts that are not loopback.

    A page served under such a host through a TLS proxy sends an ``https`` origin
    while this server sees plain HTTP, so both schemes are trusted, on any port
    unless the name carries one.

    Args:
        allowed_hosts: The host names ``HARBORRAG_MCP_ALLOWED_HOSTS`` lists.

    Returns:
        One origin pattern per scheme for each host.
    """
    return tuple(
        f"{scheme}://{host}" if ":" in host else f"{scheme}://{host}:*"
        for host in allowed_hosts
        if host not in _LOCAL_HOSTS
        for scheme in ("http", "https")
    )


def validate_http_bind(
    *, host: str, port: int, path: str, allowed_hosts: Sequence[str] = ()
) -> None:
    """Require loopback serving unless the hosts that clients use are named.

    A container listens on every interface while its runtime publishes the port, so
    it names the hosts it serves, and the Host header check turns away browsers
    sent there under another name. ``require_acknowledged_bind`` decides whether
    such a bind is accepted at all. Remote deployments still terminate TLS at a
    proxy.
    """
    if host not in _LOCAL_HOSTS and not allowed_hosts:
        raise ValueError(
            "local MCP HTTP may bind only to 127.0.0.1, localhost, or ::1 unless "
            "HARBORRAG_MCP_ALLOWED_HOSTS names the hosts clients use; "
            "use a TLS reverse proxy and production token verifier for remote access"
        )
    if not 1 <= port <= 65_535:
        raise ValueError("MCP HTTP port must be between 1 and 65535")
    if not path.startswith("/") or path == "/" or path.endswith("/"):
        raise ValueError(
            "MCP HTTP path must start with '/', must not be '/', and must not end with '/'"
        )


def create_local_token_verifier(token: str) -> TokenVerifier:
    """Create the verifier of the static owner token.

    The owner administers this server's configuration and reads no data, so its token
    carries the admin scope and no tenant. Every tool call made with it is refused,
    because only a HarborRAG key has a caller.

    Args:
        token: The owner token, already validated.

    Returns:
        A verifier that accepts ``token`` alone.
    """
    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

    return cast(
        "TokenVerifier",
        StaticTokenVerifier(
            tokens={
                token: {
                    "client_id": "harborrag-local",
                    "sub": "harborrag-local",
                    "role": "owner",
                    "scopes": [_REQUIRED_SCOPE, ADMIN_SCOPE],
                }
            },
            required_scopes=[_REQUIRED_SCOPE],
        ),
    )


def create_api_key_owner_verifier(
    *, bearer_token: str | None, acknowledgement: str | None
) -> TokenVerifier | None:
    """Return the owner token's verifier to accept beside the keys, or ``None`` for none.

    ``api_key`` mode serves remote callers through a TLS proxy, so the loopback bind no
    longer limits who can present the static owner token. It is shared, never expires and
    cannot be revoked, and it lists every tenant and edits the configuration for all of
    them, so an operator has to ask for it. It never reads a tenant's data.

    Args:
        bearer_token: ``HARBORRAG_MCP_BEARER_TOKEN``, or ``None`` when unset.
        acknowledgement: The value of ``HARBORRAG_MCP_ALLOW_OWNER_TOKEN``; only ``true``
            accepts the token. Without it a set token is ignored with a warning.

    Returns:
        The owner token's verifier, or ``None`` when none is set or accepted.
    """
    token = (bearer_token or "").strip()
    if not token:
        return None
    if (acknowledgement or "").strip().lower() != "true":
        logger.warning(
            "HARBORRAG_MCP_BEARER_TOKEN is ignored in api_key mode; set "
            "HARBORRAG_MCP_ALLOW_OWNER_TOKEN=true to let its holder administer every tenant"
        )
        return None
    return create_local_token_verifier(validate_bearer_token(token))


@dataclass(frozen=True, slots=True)
class RouteAccess:
    """Who may call the HTTP routes, and how often.

    Attributes:
        token_verifier: Checks each request's bearer token.
        limiter: Bounds each credential's requests on ``/mcp`` and ``/api/tools``
            together; the default ``RequestLimits`` when not given.
    """

    token_verifier: TokenVerifier
    limiter: CredentialLimiter = field(default_factory=lambda: CredentialLimiter(RequestLimits()))


def register_http_routes(
    server: FastMCP[Any],
    *,
    mcp_path: str,
    registry: McpServer,
    configuration: McpConfigurationStore,
    access: RouteAccess,
) -> None:
    """Attach the status, health, configuration and tool routes, and limit tool traffic."""
    token_verifier = access.token_verifier
    limiter = access.limiter
    limit_mcp_requests(server, limiter)
    tool_names = [spec.name for spec in registry.list_tools()]
    server.custom_route("/", methods=["GET"], include_in_schema=False)(
        _status_handler(mcp_path, tool_names)
    )
    server.custom_route("/healthz", methods=["GET"], include_in_schema=False)(
        _health_handler(mcp_path, tool_names)
    )
    server.custom_route("/api/config", methods=["GET"], include_in_schema=False)(
        _get_configuration_handler(configuration, token_verifier)
    )
    server.custom_route("/api/config", methods=["PUT"], include_in_schema=False)(
        _replace_configuration_handler(configuration, token_verifier)
    )
    server.custom_route("/api/config/reload", methods=["POST"], include_in_schema=False)(
        _reload_configuration_handler(configuration, token_verifier)
    )
    server.custom_route("/api/tools", methods=["GET"], include_in_schema=False)(
        _list_tools_handler(registry, token_verifier, limiter)
    )
    server.custom_route("/api/tools/call", methods=["POST"], include_in_schema=False)(
        _call_tool_handler(registry, token_verifier, limiter)
    )


def register_health_route(
    server: FastMCP[Any],
    *,
    mcp_path: str,
    tool_names: list[str],
    service: str,
    limiter: CredentialLimiter | None = None,
) -> None:
    """Attach only the unauthenticated health route, for the Explorer UI server.

    ``limiter`` bounds each credential's requests on ``/mcp``; without one, the
    default ``RequestLimits`` apply.
    """
    limit_mcp_requests(server, limiter or CredentialLimiter(RequestLimits()))
    server.custom_route("/healthz", methods=["GET"], include_in_schema=False)(
        _health_handler(mcp_path, tool_names, service=service)
    )


def _status_handler(
    mcp_path: str,
    tool_names: list[str],
) -> Callable[[Request], Awaitable[Response]]:
    from starlette.responses import HTMLResponse

    async def status_page(request: Request) -> HTMLResponse:
        del request
        nonce = secrets.token_urlsafe(18)
        return HTMLResponse(
            _status_page(mcp_path=mcp_path, tool_names=tool_names, nonce=nonce),
            headers=browser_security_headers(nonce),
        )

    return status_page


def _health_handler(
    mcp_path: str,
    tool_names: list[str],
    *,
    service: str = "harborrag-mcp",
) -> Callable[[Request], Awaitable[Response]]:
    from starlette.responses import JSONResponse

    async def health(request: Request) -> JSONResponse:
        del request
        return JSONResponse(
            {
                "status": "ok",
                "service": service,
                "transport": "streamable-http",
                "mcp_path": mcp_path,
                "authentication": "bearer",
                "tool_count": len(tool_names),
            },
            headers={"Cache-Control": "no-store"},
        )

    return health


def _get_configuration_handler(
    configuration: McpConfigurationStore,
    token_verifier: TokenVerifier,
) -> Callable[[Request], Awaitable[Response]]:
    @owner_only(token_verifier)
    async def get_configuration(request: Request, principal_id: str) -> JSONResponse:
        authorize_administration(request)
        return configuration_response(configuration.describe())

    return get_configuration


def _replace_configuration_handler(
    configuration: McpConfigurationStore,
    token_verifier: TokenVerifier,
) -> Callable[[Request], Awaitable[Response]]:
    @owner_only(token_verifier)
    async def replace_configuration(request: Request, principal_id: str) -> JSONResponse:
        try:
            authorize_administration(request)
            payload = await _bounded_json(request, maximum=_MAX_CONFIGURATION_REQUEST_BYTES)
            if not isinstance(payload, dict) or not isinstance(payload.get("configuration"), dict):
                raise ValueError("request must contain a configuration object")
            expected_revision = payload.get("expected_revision")
            if expected_revision is not None and not isinstance(expected_revision, str):
                raise ValueError("expected_revision must be a string")
            updated = McpConfiguration.model_validate(payload["configuration"])
            description = configuration.replace(
                updated,
                principal_id=principal_id,
                expected_revision=expected_revision,
            )
        except (ConfigurationRevisionError, ConfigurationReadOnlyError) as exc:
            return error_response(str(exc), status_code=409)
        except (ValidationError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return error_response(str(exc), status_code=422)
        return configuration_response(description)

    return replace_configuration


def _reload_configuration_handler(
    configuration: McpConfigurationStore,
    token_verifier: TokenVerifier,
) -> Callable[[Request], Awaitable[Response]]:
    @owner_only(token_verifier)
    async def reload_configuration(request: Request, principal_id: str) -> JSONResponse:
        try:
            authorize_administration(request)
            description = configuration.reload(principal_id=principal_id)
        except (ValidationError, ValueError) as exc:
            return error_response(str(exc), status_code=422)
        return configuration_response(description)

    return reload_configuration


def _list_tools_handler(
    registry: McpServer,
    token_verifier: TokenVerifier,
    limiter: CredentialLimiter,
) -> Callable[[Request], Awaitable[Response]]:
    """Build the route that lists a caller's tool catalog.

    A key's catalog is for the tenant ``check_request`` resolves for a search: the
    tenant the request names, else the caller's own. A tenant outside the grants
    answers as one that does not exist, and is counted as a refused tenant. The owner
    token administers the server, so it may list any tenant's catalog. A token that is
    neither a key nor the owner's is refused. A request that names no tenant also gets
    the tenants the caller may choose: a key's own tenant, or, for the owner and a key
    over every tenant, the tenants that hold content and the ones the server was
    started with. The response carries the caller's role, so the page can say that
    configuration needs the owner token. The named tenant is checked as a tool call's
    ``tenant_id`` is, so a blank, ``*`` or over-long one answers 422 for every caller.
    """

    @reader_or_owner(token_verifier)
    @limit_requests(limiter)
    async def list_tools(request: Request, principal_id: str) -> JSONResponse:
        del principal_id
        tenant_value = request.query_params.get("tenant_id")
        try:
            named = named_tenant(request.query_params)
        except HarborValidationError as exc:
            return error_response(str(exc), status_code=422)
        try:
            tenant_id, any_tenant = await _catalog_tenant(request, registry, named)
        except Exception as exc:
            if access_outcome(exc) is None:
                raise
            registry.count_refusal(exc)
            return error_response(refusal_text(exc), status_code=refusal_status(exc))
        tools = [
            {
                "name": spec.name,
                "description": spec.description,
                "input_schema": spec.input_schema,
                "capability": spec.capability,
            }
            for spec in registry.list_tools(tenant_id)
        ]
        catalog: dict[str, object] = {
            "tenant_id": tenant_id,
            "tools": tools,
            "role": getattr(request.state, "token_role", "owner"),
        }
        if tenant_value is None:
            catalog["any_tenant"] = any_tenant
            catalog["tenants"] = await registry.tenant_choices() if any_tenant else [tenant_id]
        return configuration_response(catalog)

    return list_tools


async def _catalog_tenant(
    request: Request, registry: McpServer, named: TenantId | None
) -> tuple[str | None, bool]:
    """Return the tenant whose catalog to list, and whether the caller may choose any tenant.

    Args:
        request: The authenticated catalog request.
        registry: The registry whose access service decides a key's tenant.
        named: The tenant the request names, already validated, or ``None``.

    Returns:
        The tenant, or ``None`` for the global catalog, and whether every tenant is on offer.

    Raises:
        Unauthorized: The token is neither a key nor the owner token.
        HarborNotFoundError: A key names a tenant outside its grants.
        HarborAuthorizationUnavailableError: The key's permissions could not be read.
    """
    try:
        caller = caller_of_token(getattr(request.state, "access_token", None))
    except HarborAuthError:
        authorize_administration(request)
        return named, True
    if registry.access is None:
        raise HarborInvariantError("the MCP registry has no access service for key callers")
    try:
        context = await registry.access.check_request(
            caller, AccessRequest(Action.SEARCH, tenant_id=named)
        )
    except TenantRequiredError:
        return None, True
    return str(context.tenant_id), False


def _call_tool_handler(
    registry: McpServer,
    token_verifier: TokenVerifier,
    limiter: CredentialLimiter,
) -> Callable[[Request], Awaitable[Response]]:
    """Build the route that runs one tool for the Tool Playground.

    The call runs for the caller of the verified key, exactly as on the MCP transport. A
    token without a caller, such as the owner token, gets 403, and a key whose
    permissions cannot be read gets 503. Both refusals are audited under the
    unauthenticated principal and counted as calls of the named tool, as the MCP
    transport audits and counts them. An access refusal, one
    inside an exception group included, is answered with its own status and its outcome
    text, so an outage never reads as not found. A malformed request and a refusal
    ``call_tool`` raises before the tool runs are the caller's to correct, so they are
    answered in full with 422 or 403. A failure inside the tool is answered with its
    exception type only, and logged with the tool's name and where it was raised,
    without any exception message. A name no tool of the registry has is logged as
    ``unknown``, because it is text the caller typed.
    """

    @reader_or_owner(token_verifier)
    @limit_requests(limiter)
    async def call_tool(request: Request, principal_id: str) -> JSONResponse:
        del principal_id
        try:
            name, arguments = await _tool_call(request)
        except (ValueError, RecursionError) as exc:
            return error_response(str(exc), status_code=422)
        try:
            caller = caller_of_token(getattr(request.state, "access_token", None))
        except Exception as exc:
            if access_outcome(exc) is None:
                raise
            await registry.refuse_unresolved_caller(name, arguments, exc)
            if isinstance(exc, HarborAuthError):
                return error_response(_NO_CALLER_MESSAGE, status_code=403)
            return error_response(refusal_text(exc), status_code=refusal_status(exc))
        try:
            result = await registry.call_tool(name, arguments, caller=caller)
        except Exception as exc:  # noqa: BLE001 - the route's boundary; logged without the message
            if access_outcome(exc) is not None:
                return error_response(refusal_text(exc), status_code=refusal_status(exc))
            if is_caller_correctable(exc):
                refused = 403 if isinstance(exc, PermissionError) else 422
                return error_response(str(exc), status_code=refused)
            logger.error(
                "MCP playground tool %s failed with %s\n%s",
                _catalog_name(registry, name),
                type(exc).__name__,
                _message_free_traceback(exc),
            )
            return error_response(
                f"tool execution failed ({type(exc).__name__})",
                status_code=500,
            )
        return configuration_response({"name": name, "result": result})

    return call_tool


def _catalog_name(registry: McpServer, name: str) -> str:
    """Return ``name`` when it is a tool of the registry's catalog, else ``unknown``."""
    return name if any(spec.name == name for spec in registry.catalog_specs()) else UNKNOWN_TOOL


def _message_free_traceback(error: BaseException) -> str:
    """Say where ``error`` and the errors behind it were raised, without their messages.

    A tool's error message can quote a credential or the corpus text it read, so
    only each exception's type and its frames are kept.
    """
    sections: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames = "".join(traceback.format_tb(current.__traceback__))
        sections.append(f"{type(current).__name__} raised at:\n{frames}")
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return "\n".join(sections).rstrip()


async def _tool_call(request: Request) -> tuple[str, dict[str, object]]:
    """Read the tool name and its arguments from a playground request body.

    Args:
        request: The playground's request to run a tool.

    Returns:
        The tool's name without surrounding whitespace, and its arguments.

    Raises:
        ValueError: The body is not the JSON object the playground sends, or it
            is over the request budget.
    """
    payload = await _bounded_json(request, maximum=_MAX_TOOL_REQUEST_BYTES)
    if not isinstance(payload, dict):
        raise ValueError("request body must be an object")
    name = payload.get("name")
    arguments = payload.get("arguments")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    return name.strip(), arguments


async def _bounded_json(request: Request, *, maximum: int) -> object:
    """Read a JSON body without allocating beyond the HTTP boundary budget."""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError as exc:
            raise ValueError("Content-Length must be an integer") from exc
        if declared < 0 or declared > maximum:
            raise ValueError("request body budget exceeded")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > maximum:
            raise ValueError("request body budget exceeded")
        body.extend(chunk)
    return json.loads(body)


def _status_page(*, mcp_path: str, tool_names: list[str], nonce: str) -> str:
    """Render the operator status page from its standalone HTML template.

    The template is a real ``.html`` file, so its markup, CSS and browser
    JavaScript stay lintable. Placeholders are replaced in one pass, so a
    substituted value that contains another placeholder is not rewritten.
    """
    substitutions = {
        "__MCP_ENDPOINT__": escape(mcp_path),
        "__MCP_TOOLS__": "".join(f"<li><code>{escape(name)}</code></li>" for name in tool_names),
        "__MCP_NONCE__": escape(nonce, quote=True),
    }
    return _PLACEHOLDER.sub(lambda match: substitutions[match.group(0)], _STATUS_TEMPLATE)
