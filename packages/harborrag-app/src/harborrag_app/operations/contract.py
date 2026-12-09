"""The route registry: every ``/v1`` operation's class, action, response model and flags.

The HTTP routes read their decorator arguments and access class from ``OPERATIONS``; the CLI
reads the same entries to enforce the role and to print the body the route would return.
Routes outside it are in ``PUBLIC_ROUTES``, each pinned to its path in ``PUBLIC_ROUTE_PATHS``.
Nothing here imports a web framework; the response models live in schema modules that do not
either.

Start from: OPERATIONS, PUBLIC_ROUTES, PUBLIC_ROUTE_PATHS, route_access, route_kwargs, dump_body.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from types import MappingProxyType
from typing import Any, Literal

from pydantic import BaseModel, TypeAdapter

from harborrag_app.operations.schemas.access_admin import (
    ExplainOut,
    GrantCreatedOut,
    GrantPage,
    GroupCreatedOut,
    GroupPage,
    KeyIssuedOut,
    KeyPage,
    MemberPage,
    MembershipOut,
    UserCreatedOut,
    UserPage,
)
from harborrag_app.operations.schemas.chat import (
    ChatCompletionResponse,
    MessageList,
    Session,
    SessionList,
)
from harborrag_app.operations.schemas.connections import (
    ConnectionChipPage,
    ConnectionOut,
    ConnectionPage,
    ConnectionTestOut,
    IngestionOut,
    JobAcceptedOut,
    ProjectOut,
    ProjectPage,
    SourceTypePage,
)
from harborrag_app.operations.schemas.ingestions import (
    FailurePage,
    FailureRetryAccepted,
    IngestionDocumentPage,
    IngestionPage,
)
from harborrag_app.operations.schemas.me import MeOut
from harborrag_app.operations.schemas.schedules import ScheduleOut, SchedulePage
from harborrag_app.operations.schemas.search import SearchResponse
from harborrag_app.operations.schemas.settings import SettingsOut, SettingsPatchOut
from harborrag_core.domain.member import Role
from harborrag_core.security.access_rules import Action, required_role
from harborrag_core.security.grants import GrantRole

RateBucket = Literal["default", "chat"]

LEGACY_ROLE: Mapping[GrantRole, Role] = MappingProxyType(
    {GrantRole.READER: "reader", GrantRole.INGESTOR: "editor", GrantRole.ADMIN: "admin"}
)


class RouteClass(StrEnum):
    """How the key check treats a route."""

    PROTECTED = "protected"
    ADMIN = "admin"
    CLOSED = "closed"
    PUBLIC = "public"


class TargetCheck(StrEnum):
    """What the key check validates about the resource a route names."""

    TENANT = "tenant"
    USE_CASE = "use_case"


@dataclass(frozen=True, slots=True)
class RouteAccess:
    """The class and action the key check applies to one route.

    A ``PROTECTED`` route needs the reader role; an ``ADMIN`` route needs a higher one. A
    ``CLOSED`` route is refused under ACL whatever the role.

    Attributes:
        route_class: How the key check treats the route.
        action: What the caller asks to do, which fixes the role it needs.
        target: Whether the check covers the tenant or leaves the target to the use case.
        bucket: Rate-limit bucket the request is charged to.
    """

    route_class: RouteClass
    action: Action
    target: TargetCheck = TargetCheck.TENANT
    bucket: RateBucket = "default"

    def __post_init__(self) -> None:
        """Reject an action whose role does not fit the route class."""
        is_reader = required_role(self.action) is GrantRole.READER
        if self.route_class is RouteClass.PROTECTED and not is_reader:
            msg = f"a protected route needs a reader action, not {self.action}"
            raise ValueError(msg)
        if self.route_class is RouteClass.ADMIN and is_reader:
            msg = f"an admin route needs an action above reader, not {self.action}"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class OperationSpec:
    """How one operation is guarded and serialized.

    Attributes:
        access: Class and action the key check applies.
        response_model: Model or type of the success body; ``None`` when it has none or streams.
        status_code: Status of the success response.
        by_alias: Whether the body is serialized with field aliases.
        exclude_unset: Whether fields the handler did not set are left out of the body.
        port: Whether the route is served through the ``Operations`` port.
    """

    access: RouteAccess
    response_model: Any = None
    status_code: int = 200
    by_alias: bool = True
    exclude_unset: bool = False
    port: bool = True

    @property
    def role(self) -> Role:
        """The legacy role level of the access action."""
        return LEGACY_ROLE[required_role(self.access.action)]


def protected(action: Action, *, bucket: RateBucket = "default") -> RouteAccess:
    """Return the access of a route any reader may call."""
    return RouteAccess(RouteClass.PROTECTED, action, bucket=bucket)


def admin(action: Action, target: TargetCheck = TargetCheck.TENANT) -> RouteAccess:
    """Return the access of a route that needs ingestor or admin."""
    return RouteAccess(RouteClass.ADMIN, action, target)


def closed(action: Action, *, bucket: RateBucket = "default") -> RouteAccess:
    """Return the access of a route refused under ACL until a later change opens it."""
    return RouteAccess(RouteClass.CLOSED, action, bucket=bucket)


def _spec(
    access: RouteAccess,
    response_model: object = None,
    *,
    status_code: int = 200,
    exclude_unset: bool = False,
    port: bool = True,
) -> OperationSpec:
    """Build an entry; the keywords are the non-default ``OperationSpec`` fields."""
    return OperationSpec(
        access, response_model, status_code=status_code, exclude_unset=exclude_unset, port=port
    )


_VIEW = Action.VIEW_SOURCES
_INGEST = Action.RUN_INGESTION
_SETTINGS = Action.MANAGE_SETTINGS
_ACCESS = Action.MANAGE_ACCESS
_USE_CASE = TargetCheck.USE_CASE

OPERATIONS: Mapping[str, OperationSpec] = {
    "me": _spec(protected(Action.SEARCH), MeOut, port=False),
    "search": _spec(protected(Action.SEARCH), SearchResponse),
    "create_user": _spec(admin(_ACCESS), UserCreatedOut, status_code=201, port=False),
    "list_users": _spec(admin(_ACCESS), UserPage, port=False),
    "create_group": _spec(admin(_ACCESS), GroupCreatedOut, status_code=201, port=False),
    "list_groups": _spec(admin(_ACCESS), GroupPage, port=False),
    "delete_group": _spec(admin(_ACCESS), status_code=204, port=False),
    "add_member": _spec(admin(_ACCESS), MembershipOut, status_code=201, port=False),
    "list_members": _spec(admin(_ACCESS), MemberPage, port=False),
    "remove_member": _spec(admin(_ACCESS), status_code=204, port=False),
    "create_grant": _spec(admin(_ACCESS, _USE_CASE), GrantCreatedOut, status_code=201, port=False),
    "list_grants": _spec(admin(_ACCESS, _USE_CASE), GrantPage, port=False),
    "revoke_grant": _spec(admin(_ACCESS, _USE_CASE), status_code=204, port=False),
    "issue_key": _spec(admin(_ACCESS), KeyIssuedOut, status_code=201, port=False),
    "list_keys": _spec(admin(_ACCESS), KeyPage, port=False),
    "revoke_key": _spec(admin(_ACCESS), status_code=204, port=False),
    "explain_access": _spec(admin(_ACCESS, _USE_CASE), ExplainOut, port=False),
    "list_source_types": _spec(admin(_VIEW), SourceTypePage),
    "list_connections": _spec(admin(_VIEW), ConnectionPage),
    "get_connection": _spec(admin(_VIEW), ConnectionOut),
    "put_connection": _spec(admin(_INGEST), ConnectionOut),
    "delete_connection": _spec(admin(_INGEST), JobAcceptedOut, status_code=202),
    "test_connection": _spec(admin(_INGEST), ConnectionTestOut),
    "list_projects": _spec(admin(_SETTINGS), ProjectPage),
    "get_project": _spec(admin(_SETTINGS), ProjectOut),
    "put_project": _spec(admin(_SETTINGS), ProjectOut),
    "delete_project": _spec(admin(_SETTINGS), status_code=204),
    "list_searchable_connections": _spec(closed(Action.SEARCH), ConnectionChipPage),
    "start_ingestion": _spec(admin(_INGEST), IngestionOut, status_code=202),
    "list_ingestions": _spec(admin(_INGEST), IngestionPage),
    "get_ingestion": _spec(admin(_INGEST), IngestionOut),
    "list_ingestion_documents": _spec(admin(_INGEST), IngestionDocumentPage),
    "stream_ingestion": _spec(admin(_INGEST)),
    "pause_ingestion": _spec(admin(_INGEST), IngestionOut),
    "resume_ingestion": _spec(admin(_INGEST), IngestionOut),
    "cancel_ingestion": _spec(admin(_INGEST), IngestionOut),
    "retry_ingestion_failures": _spec(admin(_INGEST), IngestionOut, status_code=202),
    "list_failures": _spec(admin(_INGEST), FailurePage, exclude_unset=True),
    "retry_failures": _spec(admin(_INGEST), FailureRetryAccepted, status_code=202),
    "list_schedules": _spec(admin(_INGEST), SchedulePage),
    "get_schedule": _spec(admin(_INGEST), ScheduleOut),
    "put_schedule": _spec(admin(_INGEST), ScheduleOut),
    "delete_schedule": _spec(admin(_INGEST), status_code=204),
    "pause_schedule": _spec(admin(_INGEST), ScheduleOut),
    "resume_schedule": _spec(admin(_INGEST), ScheduleOut),
    "trigger_schedule": _spec(admin(_INGEST), IngestionOut, status_code=202),
    "read_settings": _spec(admin(_VIEW), SettingsOut),
    "patch_settings": _spec(admin(_SETTINGS), SettingsPatchOut),
    "settings_schema": _spec(admin(_VIEW), dict[str, Any]),
    "create_chat_completion": _spec(
        protected(Action.SEARCH, bucket="chat"), ChatCompletionResponse
    ),
    "create_chat_session": _spec(protected(Action.SEARCH), Session, status_code=201),
    "list_chat_sessions": _spec(protected(Action.SEARCH), SessionList),
    "list_conversation_messages": _spec(closed(Action.SEARCH), MessageList),
}


PUBLIC_ROUTES: Mapping[str, str] = MappingProxyType(
    {
        "healthz": "liveness probe, no data",
        "readyz": "readiness probe, no data",
        "_redirect_root": "redirects to the API docs",
        "openapi": "API schema, no data",
        "swagger_ui_html": "API docs page, no data",
        "swagger_ui_redirect": "API docs sign-in redirect, no data",
    }
)

PUBLIC_ROUTE_PATHS: Mapping[str, str] = MappingProxyType(
    {
        "healthz": "/healthz",
        "readyz": "/readyz",
        "_redirect_root": "/",
        "openapi": "/openapi.json",
        "swagger_ui_html": "/docs",
        "swagger_ui_redirect": "/docs/oauth2-redirect",
    }
)
"""The one path each ``PUBLIC_ROUTES`` name may serve, so its name alone never opens a path."""


def route_access(name: str) -> RouteAccess | None:
    """Return the access of the route called ``name``, or ``None`` when it is not an operation."""
    spec = OPERATIONS.get(name)
    return spec.access if spec is not None else None


def route_kwargs(operation_id: str) -> dict[str, Any]:
    """Return the route decorator arguments that follow from an operation's entry.

    Args:
        operation_id: Key of ``OPERATIONS``, the route function's name.

    Returns:
        ``response_model``, ``status_code`` and the two ``response_model_*`` flags.
    """
    spec = OPERATIONS[operation_id]
    return {
        "response_model": spec.response_model,
        "status_code": spec.status_code,
        "response_model_by_alias": spec.by_alias,
        "response_model_exclude_unset": spec.exclude_unset,
    }


@cache
def _adapter(operation_id: str) -> TypeAdapter[Any]:
    """Validate and dump against the entry's response model."""
    return TypeAdapter(OPERATIONS[operation_id].response_model)


def dump_body(operation_id: str, body: object) -> object:
    """Serialize ``body`` the way the operation's route serializes its response.

    Args:
        operation_id: Key of ``OPERATIONS``.
        body: What the operation returned: a model, a dict or a list.

    Returns:
        JSON-ready data validated into the response model, with the entry's flags applied;
        for an operation with no response model, a model dumped as JSON data (the route's
        hand-built 202 body) or any other ``body`` unchanged.
    """
    spec = OPERATIONS[operation_id]
    if spec.response_model is None:
        return body.model_dump(mode="json") if isinstance(body, BaseModel) else body
    adapter = _adapter(operation_id)
    return adapter.dump_python(
        adapter.validate_python(body),
        mode="json",
        by_alias=spec.by_alias,
        exclude_unset=spec.exclude_unset,
    )
