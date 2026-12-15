"""The one key check every ``/v1`` route runs before its handler.

The checks run in a fixed order and the first failure decides: a route missing from the
registry fails closed, a bad key is 401, a malformed tenant is 422, a tenant or item outside
the grants is 404, a role too low is 403, a closed route is 403, and then the call is charged
to the caller's rate.
The raw key never reaches a log line or an error message.

Typical usage example:

    public = APIRouter(prefix="/v1", dependencies=[Depends(authorize_request)])
"""

from __future__ import annotations

import logging
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, assert_never

from fastapi import Depends, Request, Security, routing
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials
from starlette.routing import BaseRoute, Route

from harborrag_app.operations.contract import RouteAccess, RouteClass, TargetCheck, route_access
from harborrag_app.operations.principal import Principal, principal_for
from harborrag_core.contracts.errors import (
    ClosedUnderAclError,
    HarborAuthError,
    HarborConfigurationError,
)
from harborrag_core.observability.log_events import log_event
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import Action
from harborrag_core.security.context import AccessContext
from harborrag_core.security.grants import CallerAccess
from harborrag_engine.security.access_service import AccessRequest, AccessService

from ..rate_limit import charge
from .dependencies import UNAUTHENTICATED, bearer_scheme, get_access_service
from .tenancy import requested_tenant

logger = logging.getLogger("harborrag.app.api.auth")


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
    if credentials is None:
        raise HarborAuthError(UNAUTHENTICATED)
    return await _caller_access(service, credentials.credentials)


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
        ClosedUnderAclError: The route is closed to every caller for now.
        HarborAuthorizationUnavailableError: The permission store could not be read.
        HarborRateLimitError: The caller's rate window is full.
    """
    route = _registered_access(request)
    context = await service.check_request(
        access, AccessRequest(_checked_action(route), tenant_id=tenant)
    )
    if route.route_class is RouteClass.CLOSED:
        raise ClosedUnderAclError()
    principal = principal_for(access, context.tenant_id)
    await charge(request, principal, route.bucket)
    return AuthorizedRequest(access, context, principal)


AuthorizedDependency = Annotated[AuthorizedRequest, Depends(authorize_request)]


def _registered_access(request: Request) -> RouteAccess:
    """Return the registry's entry of the matched route, or fail closed without one."""
    route = route_access(_route_name(request))
    if route is None:
        raise HarborConfigurationError("route has no access classification")
    return route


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
    iterate = getattr(routing, "iter_route_contexts", None)
    if iterate is None:
        yield from (route for route in routes if isinstance(route, APIRoute))
        return
    for context in iterate(routes):
        if isinstance(context.original_route, APIRoute):
            yield context
