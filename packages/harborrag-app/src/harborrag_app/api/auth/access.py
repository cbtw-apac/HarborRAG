"""The one key check every ``/v1`` route runs before its handler, and the gate that proves it.

The checks run in a fixed order and the first failure decides: a route missing from the
registry fails closed, a bad key is 401, a malformed tenant is 422, a tenant or item outside
the grants is 404, a role too low is 403, and then the call is charged to the caller's rate.
The raw key never reaches a log line or an error message. ``route_access_violations`` is
the CI gate: every route the app serves must be classified, and every operation must run
this check.

Typical usage example:

    public = APIRouter(prefix="/v1", dependencies=[Depends(authorize_request)])
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Generator, Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, assert_never

from fastapi import Depends, FastAPI, Request, Security, routing
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials
from starlette.routing import BaseRoute, Mount, Route

from harborrag_app.operations.contract import (
    OPERATIONS,
    PUBLIC_ROUTE_PATHS,
    PUBLIC_ROUTES,
    RouteAccess,
    TargetCheck,
    route_access,
)
from harborrag_app.operations.principal import Principal, principal_for
from harborrag_core.contracts.errors import HarborAuthError, HarborConfigurationError
from harborrag_core.observability.log_events import log_event
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import Action
from harborrag_core.security.context import AccessContext
from harborrag_core.security.grants import CallerAccess
from harborrag_engine.security.access_service import AccessRequest, AccessService
from harborrag_engine.security.decision import name_operation, note_caller

from ..rate_limit import charge
from ..sse import StreamRecheck
from .dependencies import UNAUTHENTICATED, bearer_scheme, get_access_service
from .tenancy import requested_tenant

logger = logging.getLogger("harborrag.app.api.auth")
_GUARDED_PREFIX = "/v1"
"""Path prefix of the routes that need a key, so a public route may not sit under it."""
_UNCHECKED_SUBTREE = "serves a subtree the gate cannot check"
"""Why a mounted app or front-end files fail the gate."""


@dataclass(frozen=True, slots=True)
class AuthorizedRequest:
    """A request whose key passed the check, with what the caller may reach.

    Attributes:
        access: The caller, its groups and their grants, as the key resolved them.
        context: The tenant the request acts in and the scope searches filter on.
        principal: The caller as the operations' role checks read it.
    """

    access: CallerAccess
    context: AccessContext
    principal: Principal


async def authenticate_caller(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer_scheme)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> CallerAccess:
    """Resolve the request's key, before anything else of the request is read.

    Once the route is found in the registry, its name becomes the operation of the
    request's access decision record, before the key is read, so a missing key is recorded.
    The verified caller is noted on it at once: a request refused for its tenant value next
    would otherwise read as a permission outage.

    Args:
        request: The request being served.
        credentials: The ``Authorization: Bearer`` credential, if any.
        service: Resolves keys.

    Returns:
        The caller, its groups and their grants.

    Raises:
        HarborConfigurationError: The route has no entry in the registry (opaque 500).
        HarborAuthError: The key is missing or invalid (401).
        HarborAuthorizationUnavailableError: The permission store could not be read.
    """
    _registered_access(request)
    name_operation(_route_name(request))
    access = await _caller_access(service, _raw_key(credentials))
    note_caller(access)
    return access


async def authorize_request(
    request: Request,
    access: Annotated[CallerAccess, Depends(authenticate_caller)],
    tenant: Annotated[TenantId | None, Depends(requested_tenant)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> AuthorizedRequest:
    """Check the request's key against its route's entry in the registry.

    FastAPI runs this once per request, however many dependencies ask for it. It resolves
    the parameters in order, so ``access`` must come before ``tenant``: a bad key is then
    refused before the tenant is validated.

    Args:
        request: The request being served.
        access: The caller the key resolved to.
        tenant: The tenant the request names, or ``None`` for the key's own.
        service: Decides what the caller may do.

    Returns:
        The caller's access, the decision and the principal for the role checks.

    Raises:
        HarborConfigurationError: The route has no entry in the registry (opaque 500).
        HarborAuthError: The role is too low (403).
        TenantRequiredError: A caller who reaches every tenant named none.
        HarborNotFoundError: The tenant lies outside the caller's grants.
        HarborAuthorizationUnavailableError: The permission store could not be read.
        HarborRateLimitError: The caller's rate window is full.
    """
    route = _registered_access(request)
    context = await service.check_request(
        access, AccessRequest(_checked_action(route), tenant_id=tenant)
    )
    principal = principal_for(access, context.tenant_id)
    await charge(request, principal, route.bucket)
    return AuthorizedRequest(access, context, principal)


AuthorizedDependency = Annotated[AuthorizedRequest, Depends(authorize_request)]


async def stream_recheck(
    request: Request,
    authorized: AuthorizedDependency,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer_scheme)],
    tenant: Annotated[TenantId | None, Depends(requested_tenant)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> StreamRecheck:
    """Return how an event stream of this request re-runs its key check while it is open.

    It runs after ``authorize_request`` and repeats the same checks on the same key,
    tenant and route. Each check holds only as long as the cached context it read, so a
    revoked key loses its stream within ``access_cache_ttl_seconds``, however old that
    context was when the stream opened. The raw key stays in the returned check and is
    never logged.

    Args:
        request: The request being served.
        authorized: The request's own key check, which must have passed.
        credentials: The ``Authorization: Bearer`` credential.
        tenant: The tenant the request names, or ``None`` for the key's own.
        service: Resolves keys and decides what the caller may do.

    Returns:
        The check, and when the request's own check stops holding.
    """
    del authorized
    route = _registered_access(request)
    raw_key = _raw_key(credentials)
    checked = AccessRequest(_checked_action(route), tenant_id=tenant)

    def holds_for() -> float:
        return service.context_lifetime(raw_key).total_seconds()

    async def check() -> float:
        await service.check_request(await _caller_access(service, raw_key), checked)
        return holds_for()

    return StreamRecheck(check, due_at=asyncio.get_running_loop().time() + holds_for())


StreamRecheckDependency = Annotated[StreamRecheck, Depends(stream_recheck)]


def _registered_access(request: Request) -> RouteAccess:
    """Return the registry's entry of the matched route, or fail closed without one."""
    route = route_access(_route_name(request))
    if route is None:
        raise HarborConfigurationError("route has no access classification")
    return route


def _raw_key(credentials: HTTPAuthorizationCredentials | None) -> str:
    """Return the presented key, or the one 401 when none was sent."""
    if credentials is None:
        raise HarborAuthError(UNAUTHENTICATED)
    return credentials.credentials


def _route_name(request: Request) -> str:
    """Return the name of the route the request matched, or ``""`` when it has none."""
    route = request.scope.get("route")
    return route.name if isinstance(route, Route) else ""


async def _caller_access(service: AccessService, raw_key: str) -> CallerAccess:
    """Resolve the key, answering every kind of rejection with the one 401 message."""
    try:
        return await service.context_for_key(raw_key)
    except HarborAuthError as exc:
        if exc.forbidden:
            raise
        log_event(logger, "api.key_rejected")
        raise HarborAuthError(UNAUTHENTICATED) from None


def _checked_action(route: RouteAccess) -> Action:
    """Return the action the key check decides on for ``route``.

    A route whose use case checks its target itself only has its tenant resolved here.
    ``SEARCH`` is the reader action that does just that.
    """
    match route.target:
        case TargetCheck.TENANT:
            return route.action
        case TargetCheck.USE_CASE:
            return Action.SEARCH
        case _:
            assert_never(route.target)


def api_routes(routes: Sequence[BaseRoute]) -> Generator[Any, None, None]:
    """Yield every API route with its full path and its routers' dependencies.

    Args:
        routes: An application's ``routes``.

    Yields:
        Any: Route-like objects with ``name``, ``path`` and ``methods``.
    """
    for context in _route_contexts(routes):
        if isinstance(getattr(context, "original_route", context), APIRoute):
            yield context


def route_access_violations(app: FastAPI) -> tuple[str, ...]:
    """List every route the registry or the key check leaves uncovered, one line each.

    Every route the app serves, plain starlette routes included, needs a path and an entry
    in ``OPERATIONS`` or ``PUBLIC_ROUTES``. An operation must run ``authorize_request``. A
    public route must serve the path ``PUBLIC_ROUTE_PATHS`` pins, outside ``/v1``. No two
    routes may share a name, and every ``OPERATIONS`` entry needs a route. A line reads
    ``"<METHODS> <path> (<name>): <reason>"``.

    A mounted app or front-end files always fail. They serve every path below their own,
    and a mounted app can replace the key check through its own ``dependency_overrides``.

    The gate reads ``app.routes`` as built. It does not see ``app.dependency_overrides`` or
    a route that the lifespan adds, so a test checks the started app for both.

    Args:
        app: The application with all its routes registered.

    Returns:
        One line per problem: each route's own problem in serving order, then front-end
        files, shared names and stale registry entries. Empty when every route passes.
    """
    served = list(_served_routes(app.routes))
    name_counts = Counter(route.name for route in served if route.name is not None)
    violations = [
        f"{route.label}: {reason}" for route in served if (reason := _violation(route)) is not None
    ]
    if _serves_front_end_files(app):
        violations.append(f"front-end files: {_UNCHECKED_SUBTREE}")
    violations.extend(
        f"{route.label}: route name shared with another route"
        for route in served
        if route.name is not None and name_counts[route.name] > 1
    )
    violations.extend(
        f"OPERATIONS ({name}): no route serves this entry"
        for name in OPERATIONS
        if name not in name_counts
    )
    return tuple(violations)


@dataclass(frozen=True, slots=True)
class _ServedRoute:
    """One route as the app serves it, with every router prefix applied.

    Attributes:
        path: The full path of the route; ``None`` for a route matched by host, not path.
        name: The route name; ``None`` for an unnamed mount or host.
        methods: The HTTP methods; empty for a mount, which takes any.
        dependant: The dependencies FastAPI runs; ``None`` for a route outside FastAPI.
        is_mount: Whether it is a mounted app, which serves every path below its own.
    """

    path: str | None
    name: str | None
    methods: frozenset[str]
    dependant: Dependant | None
    is_mount: bool

    @property
    def label(self) -> str:
        """The route as a gate line names it: methods, path and name."""
        methods = ",".join(sorted(self.methods)) or "ANY"
        path = "<no path>" if self.path is None else self.path
        return f"{methods} {path} ({self.name or 'unnamed'})"


def _route_contexts(routes: Sequence[BaseRoute]) -> Iterable[Any]:
    """Return every route with its routers' prefixes and dependencies applied.

    FastAPI 0.139 keeps an included router lazy in ``routes``, and only
    ``iter_route_contexts`` opens it. Earlier versions copy each included route into
    ``routes`` already resolved.
    """
    iterate = getattr(routing, "iter_route_contexts", None)
    return routes if iterate is None else iterate(routes)


def _served_routes(routes: Sequence[BaseRoute]) -> Iterator[_ServedRoute]:
    """Yield every route the app serves, a mounted app as one route.

    A route matched by host has no path. For a starlette route on an included router,
    FastAPI leaves the path, name and methods empty and sets them, prefix applied, only on
    its ``starlette_route`` copy.
    """
    for context in _route_contexts(routes):
        original = getattr(context, "original_route", context)
        is_api_route = isinstance(original, APIRoute)
        served = context if is_api_route else getattr(context, "starlette_route", context)
        yield _ServedRoute(
            path=getattr(served, "path", None),
            name=getattr(served, "name", None) or None,
            methods=frozenset(getattr(served, "methods", None) or ()),
            dependant=getattr(context, "dependant", None),
            is_mount=isinstance(original, Mount),
        )


def _serves_front_end_files(app: FastAPI) -> bool:
    """Whether ``app`` or a router it includes serves files through ``frontend()``.

    FastAPI keeps these out of ``routes`` and lists them only in a private method. Versions
    without ``frontend()`` have no such method and serve none.
    """
    front_end_routes = getattr(app.router, "_iter_low_priority_routes", None)
    return front_end_routes is not None and any(True for _ in front_end_routes())


def _violation(route: _ServedRoute) -> str | None:
    """Return why ``route`` fails the gate, or ``None`` when it passes."""
    if route.is_mount:
        return _UNCHECKED_SUBTREE
    if route.path is None:
        return "no path to check"
    if route.name is not None and route.name in PUBLIC_ROUTES:
        return _public_violation(route.name, route.path)
    if route.name not in OPERATIONS:
        return "no access classification"
    if not _runs_key_check(route.dependant):
        return "no key check"
    return None


def _public_violation(name: str, path: str) -> str | None:
    """Return why a public route fails the gate: under ``/v1`` or off its pinned path."""
    if _is_guarded_path(path):
        return "public route under /v1"
    pinned = PUBLIC_ROUTE_PATHS.get(name)
    return None if path == pinned else f"public route away from its pinned path {pinned}"


def _is_guarded_path(path: str) -> bool:
    """Whether ``path`` lies under the prefix whose routes need a key."""
    return path == _GUARDED_PREFIX or path.startswith(f"{_GUARDED_PREFIX}/")


def _runs_key_check(dependant: Dependant | None) -> bool:
    """Whether ``authorize_request`` is anywhere in a route's dependency tree."""
    if dependant is None:
        return False
    return any(
        dependency.call is authorize_request or _runs_key_check(dependency)
        for dependency in dependant.dependencies
    )
