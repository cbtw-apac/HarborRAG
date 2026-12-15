"""Users, groups, members, grants and keys of the caller's tenant under ``/v1/admin``.

Each route turns the request into one ``AccessAdminService`` call as the key's caller and
maps the result with a schema. The service re-checks the caller's key and grants, so a
route never checks access itself and never catches an error. The tenant is always the
key's own: no request body or cursor can name another, and ``_own_tenant_only`` refuses a
request whose header or query does.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Response

from harborrag_app.api.auth.access import AuthorizedDependency
from harborrag_app.api.dependencies import AccessAdminDependency
from harborrag_app.api.errors import documented_error_responses
from harborrag_app.api.pagination import MAX_LIMIT, PageDependency
from harborrag_app.operations.contract import route_kwargs
from harborrag_app.operations.schemas.access_admin import (
    ID_PATTERN,
    MAX_ID_CHARACTERS,
    ExplainOut,
    GrantCreatedOut,
    GrantCreateRequest,
    GrantPage,
    GroupCreatedOut,
    GroupCreateRequest,
    GroupPage,
    KeyIssuedOut,
    KeyIssueRequest,
    KeyPage,
    MemberAddRequest,
    MemberPage,
    MembershipOut,
    UserCreatedOut,
    UserCreateRequest,
    UserPage,
)
from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.schemas.ids import (
    ApiKeyId,
    DocumentId,
    GrantId,
    GroupId,
    ProjectId,
    SourceId,
    TenantId,
    UserId,
)
from harborrag_core.security.grants import Caller, CallerKind, ResourceRef
from harborrag_engine.security.access_admin_service import ADMIN_API_REVOCATION_REASON

IdPath = Annotated[str, Path(min_length=1, max_length=MAX_ID_CHARACTERS, pattern=ID_PATTERN)]
IdQuery = Annotated[str, Query(min_length=1, max_length=MAX_ID_CHARACTERS, pattern=ID_PATTERN)]
GroupFilterQuery = Annotated[
    str | None,
    Query(
        min_length=1,
        max_length=MAX_ID_CHARACTERS,
        pattern=ID_PATTERN,
        description="Only this group's grants; a group outside the tenant is not found",
    ),
]
_ONE_OWNER = "give exactly one of user_id and group_id"

_FORBIDDEN = "The key's grants reach the tenant but hold no admin grant covering it (forbidden)"
_BAD_PAGE = (
    f"limit is outside 1 to {MAX_LIMIT}, or cursor is malformed, not a "
    "well-formed ID of the listed kind (validation_error)"
)
_LIST_ERRORS = documented_error_responses({403: _FORBIDDEN, 422: _BAD_PAGE})
_LIST_MEMBERS_ERRORS = documented_error_responses(
    {403: _FORBIDDEN, 404: "No such group in the tenant (not_found)", 422: _BAD_PAGE}
)
_LIST_GRANTS_ERRORS = documented_error_responses(
    {
        403: "The key's grants reach the tenant but hold no admin grant in it (forbidden)",
        404: "The key's grants never reach the tenant, or group_id names no group of the "
        "tenant (not_found)",
        422: _BAD_PAGE,
    }
)
_LAST_ADMIN = (
    "the change would leave the tenant with no user in a group holding admin on the whole "
    "tenant; details.admin_group_ids and details.admin_user_ids name its admins (in_use)"
)
_CREATE_USER_ERRORS = documented_error_responses(
    {
        403: _FORBIDDEN,
        409: "A user of the tenant has this email in any case; details.existing_id names it "
        "(already_exists)",
    }
)
_CREATE_GROUP_ERRORS = documented_error_responses(
    {
        403: _FORBIDDEN,
        409: "The tenant has a group of this name; details.existing_id names it (already_exists)",
    }
)
_ADD_MEMBER_ERRORS = documented_error_responses(
    {
        403: _FORBIDDEN,
        404: "No such group in the tenant (not_found)",
        409: "The user is already a member; details.existing_id is <group_id>:<user_id> "
        "(already_exists)",
        422: "A field fails the schema (validation_error), or user_id names no user of the "
        "tenant (reference_not_found)",
    }
)
_CREATE_GRANT_ERRORS = documented_error_responses(
    {
        403: "The key's admin grants do not cover the target (forbidden)",
        404: "The key's grants never reach the target (not_found)",
        409: "The group already holds a grant on the target, whatever its role; "
        "details.existing_id names it (already_exists)",
        422: "A field fails the schema (validation_error), or the group, project or source "
        "is not in the tenant, named in details.field (reference_not_found)",
    }
)
_ISSUE_KEY_ERRORS: dict[int | str, dict[str, Any]] = {
    **documented_error_responses(
        {
            403: _FORBIDDEN,
            422: "A field fails the schema (validation_error), the lifetime is over the "
            "environment's cap (validation_error, field lifetime), or the owner is not in "
            "the tenant (reference_not_found, field owner)",
        }
    ),
    201: {
        "description": "The key and its secret, shown once",
        "headers": {
            "Cache-Control": {
                "description": "Always no-store: the response holds the key's secret",
                "schema": {"type": "string", "const": "no-store"},
            }
        },
    },
}
_EXPLAIN_ERRORS = documented_error_responses(
    {
        403: _FORBIDDEN,
        404: "No such user or document in the tenant (not_found)",
    }
)
_DELETE_GROUP_ERRORS = documented_error_responses(
    {
        403: _FORBIDDEN,
        404: "No such group in the tenant (not_found)",
        409: "The group still has grants, members or keys; details.grant_ids, "
        "details.member_user_ids and details.key_ids list them (in_use)",
    }
)
_REMOVE_MEMBER_ERRORS = documented_error_responses(
    {
        403: _FORBIDDEN,
        404: "No such group, user or membership in the tenant (not_found)",
        409: f"The user is the tenant's last admin: {_LAST_ADMIN}",
    }
)
_REVOKE_GRANT_ERRORS = documented_error_responses(
    {
        403: "The key's admin grants do not cover the grant's target (forbidden)",
        404: "No such grant in the tenant, or the key's grants never reach it (not_found)",
        409: f"The grant is the tenant's last admin grant with members: {_LAST_ADMIN}",
    }
)
_REVOKE_KEY_ERRORS = documented_error_responses(
    {
        403: _FORBIDDEN,
        404: "No such key in the tenant (not_found)",
    }
)


def _own_tenant_only(authorized: AuthorizedDependency) -> None:
    """Refuse a request that names another tenant than the key's own.

    The key check lets an admin of every tenant act in any tenant it names, but the
    service changes only the key's own one. Unrefused, the change would land there.

    Raises:
        HarborValidationError: ``X-Tenant-Id`` or ``tenant_id`` names another tenant.
    """
    if authorized.context.tenant_id != authorized.access.caller.tenant_id:
        raise HarborValidationError(
            "access is administered in the key's own tenant only", {"field": "tenant_id"}
        )


def _access_router(prefix: str) -> APIRouter:
    """Return a router of access administration routes, held to the key's own tenant."""
    return APIRouter(
        prefix=prefix,
        tags=["Access administration"],
        dependencies=[Depends(_own_tenant_only)],
    )


users_router = _access_router("/admin/users")
groups_router = _access_router("/admin/groups")
grants_router = _access_router("/admin/grants")
keys_router = _access_router("/admin/keys")
explain_router = _access_router("/admin/access")


def _no_store(response: Response) -> None:
    """Keep a response that shows a key's secret out of every cache."""
    response.headers["Cache-Control"] = "no-store"


@users_router.post(
    "", summary="Add a user", responses=_CREATE_USER_ERRORS, **route_kwargs("create_user")
)
async def create_user(
    body: UserCreateRequest, authorized: AuthorizedDependency, admin: AccessAdminDependency
) -> UserCreatedOut:
    """Add a person to the caller's tenant; a tenant admin only."""
    user_id = await admin.add_user(
        authorized.access, email=body.email, display_name=body.display_name
    )
    return UserCreatedOut(user_id=user_id)


@users_router.get("", summary="List users", responses=_LIST_ERRORS, **route_kwargs("list_users"))
async def list_users(
    page: PageDependency, authorized: AuthorizedDependency, admin: AccessAdminDependency
) -> UserPage:
    """List the users of the caller's tenant by user ID; a tenant admin only."""
    listed = await admin.list_users(authorized.access, limit=page.limit, cursor=page.cursor)
    return UserPage.from_page(listed)


@groups_router.post(
    "", summary="Create a group", responses=_CREATE_GROUP_ERRORS, **route_kwargs("create_group")
)
async def create_group(
    body: GroupCreateRequest, authorized: AuthorizedDependency, admin: AccessAdminDependency
) -> GroupCreatedOut:
    """Create a group in the caller's tenant; a tenant admin only."""
    group_id = await admin.create_group(authorized.access, name=body.name)
    return GroupCreatedOut(group_id=group_id)


@groups_router.get("", summary="List groups", responses=_LIST_ERRORS, **route_kwargs("list_groups"))
async def list_groups(
    page: PageDependency, authorized: AuthorizedDependency, admin: AccessAdminDependency
) -> GroupPage:
    """List the groups of the caller's tenant by group ID; a tenant admin only."""
    listed = await admin.list_groups(authorized.access, limit=page.limit, cursor=page.cursor)
    return GroupPage.from_page(listed)


@groups_router.post(
    "/{group_id}/members",
    summary="Add a member to a group",
    responses=_ADD_MEMBER_ERRORS,
    **route_kwargs("add_member"),
)
async def add_member(
    group_id: IdPath,
    body: MemberAddRequest,
    authorized: AuthorizedDependency,
    admin: AccessAdminDependency,
) -> MembershipOut:
    """Add a user of the caller's tenant to one of its groups; a tenant admin only."""
    await admin.add_member(
        authorized.access, group_id=GroupId(group_id), user_id=UserId(body.user_id)
    )
    return MembershipOut(group_id=group_id, user_id=body.user_id)


@groups_router.get(
    "/{group_id}/members",
    summary="List the members of a group",
    responses=_LIST_MEMBERS_ERRORS,
    **route_kwargs("list_members"),
)
async def list_members(
    group_id: IdPath,
    page: PageDependency,
    authorized: AuthorizedDependency,
    admin: AccessAdminDependency,
) -> MemberPage:
    """List the users in a group of the caller's tenant by user ID; a tenant admin only."""
    listed = await admin.list_members(
        authorized.access, group_id=GroupId(group_id), limit=page.limit, cursor=page.cursor
    )
    return MemberPage.from_page(listed)


@groups_router.delete(
    "/{group_id}",
    summary="Delete a group",
    responses=_DELETE_GROUP_ERRORS,
    **route_kwargs("delete_group"),
)
async def delete_group(
    group_id: IdPath, authorized: AuthorizedDependency, admin: AccessAdminDependency
) -> None:
    """Delete a group of the caller's tenant that has no grant, member or key left."""
    await admin.delete_group(authorized.access, group_id=GroupId(group_id))


@groups_router.delete(
    "/{group_id}/members/{user_id}",
    summary="Remove a member from a group",
    responses=_REMOVE_MEMBER_ERRORS,
    **route_kwargs("remove_member"),
)
async def remove_member(
    group_id: IdPath,
    user_id: IdPath,
    authorized: AuthorizedDependency,
    admin: AccessAdminDependency,
) -> None:
    """Remove a user from a group of the caller's tenant, unless it is the last admin."""
    await admin.remove_member(
        authorized.access, group_id=GroupId(group_id), user_id=UserId(user_id)
    )


@grants_router.post(
    "", summary="Grant a role", responses=_CREATE_GRANT_ERRORS, **route_kwargs("create_grant")
)
async def create_grant(
    body: GrantCreateRequest, authorized: AuthorizedDependency, admin: AccessAdminDependency
) -> GrantCreatedOut:
    """Give a group a role on the tenant, one project or one source of it.

    The caller needs an admin grant covering the target, so a project admin grants inside
    its project.
    """
    grant_id = await admin.grant(
        authorized.access,
        group_id=GroupId(body.group_id),
        target=_grant_target(body, authorized.access.caller.tenant_id),
        role=body.role,
    )
    return GrantCreatedOut(grant_id=grant_id)


@grants_router.get(
    "", summary="List grants", responses=_LIST_GRANTS_ERRORS, **route_kwargs("list_grants")
)
async def list_grants(
    page: PageDependency,
    authorized: AuthorizedDependency,
    admin: AccessAdminDependency,
    group_id: GroupFilterQuery = None,
) -> GrantPage:
    """List the grants of the caller's tenant that the caller's admin grants cover.

    A project admin sees the grants inside its projects only.
    """
    listed = await admin.list_grants(
        authorized.access,
        group_id=None if group_id is None else GroupId(group_id),
        limit=page.limit,
        cursor=page.cursor,
    )
    return GrantPage.from_page(listed)


@grants_router.delete(
    "/{grant_id}",
    summary="Revoke a grant",
    responses=_REVOKE_GRANT_ERRORS,
    **route_kwargs("revoke_grant"),
)
async def revoke_grant(
    grant_id: IdPath, authorized: AuthorizedDependency, admin: AccessAdminDependency
) -> None:
    """Revoke a grant the caller's admin grants cover.

    Explain sees the change at once. A key whose context is cached keeps the grant until
    the context expires, within 60 s.
    """
    await admin.revoke_grant(authorized.access, grant_id=GrantId(grant_id))


@keys_router.post(
    "",
    summary="Issue a key",
    responses=_ISSUE_KEY_ERRORS,
    dependencies=[Depends(_no_store)],
    **route_kwargs("issue_key"),
)
async def issue_key(
    body: KeyIssueRequest, authorized: AuthorizedDependency, admin: AccessAdminDependency
) -> KeyIssuedOut:
    """Issue a key to a user or a service group; the secret is shown in this response only."""
    issued = await admin.issue_key(
        authorized.access,
        owner=_key_owner(body, authorized.access.caller.tenant_id),
        name=body.name,
        lifetime=timedelta(days=body.expires_in_days),
    )
    return KeyIssuedOut.from_issued(issued)


@keys_router.get("", summary="List keys", responses=_LIST_ERRORS, **route_kwargs("list_keys"))
async def list_keys(
    page: PageDependency, authorized: AuthorizedDependency, admin: AccessAdminDependency
) -> KeyPage:
    """List the keys of the caller's tenant by key ID, never with a secret or its hash."""
    listed = await admin.list_keys(authorized.access, limit=page.limit, cursor=page.cursor)
    return KeyPage.from_page(listed)


@keys_router.delete(
    "/{key_id}",
    summary="Revoke a key",
    responses=_REVOKE_KEY_ERRORS,
    **route_kwargs("revoke_key"),
)
async def revoke_key(
    key_id: IdPath, authorized: AuthorizedDependency, admin: AccessAdminDependency
) -> None:
    """Revoke a key of the caller's tenant; revoking a revoked key is a no-op.

    This replica refuses the key at once, and other replicas within 60 s. The last
    admin's key can be revoked too; ``harborrag auth bootstrap-admin --reissue`` issues a
    new one.
    """
    await admin.revoke_key(
        authorized.access, key_id=ApiKeyId(key_id), reason=ADMIN_API_REVOCATION_REASON
    )


@explain_router.get(
    "/explain",
    summary="Explain a user's access to a document",
    responses=_EXPLAIN_ERRORS,
    **route_kwargs("explain_access"),
)
async def explain_access(
    user_id: IdQuery,
    document_id: IdQuery,
    authorized: AuthorizedDependency,
    admin: AccessAdminDependency,
) -> ExplainOut:
    """Tell whether a user of the tenant may read a document now, by which grant."""
    explanation = await admin.explain(
        authorized.access, user_id=UserId(user_id), document_id=DocumentId(document_id)
    )
    return ExplainOut.from_explanation(explanation)


def _grant_target(body: GrantCreateRequest, tenant_id: TenantId) -> ResourceRef:
    """Return the tenant, project or source a grant request names in the key's tenant."""
    return ResourceRef(
        tenant_id,
        None if body.project_id is None else ProjectId(body.project_id),
        None if body.source_id is None else SourceId(body.source_id),
    )


def _key_owner(body: KeyIssueRequest, tenant_id: TenantId) -> Caller:
    """Return the user, or the service group, a key request names in the key's tenant.

    The request model already requires exactly one; a request naming neither is refused
    as a validation error all the same.
    """
    if body.user_id is not None:
        return Caller(CallerKind.USER, UserId(body.user_id), tenant_id)
    if body.group_id is not None:
        return Caller(CallerKind.SERVICE, GroupId(body.group_id), tenant_id)
    raise HarborValidationError(_ONE_OWNER, {"field": "body"})


routers = (users_router, groups_router, grants_router, keys_router, explain_router)
