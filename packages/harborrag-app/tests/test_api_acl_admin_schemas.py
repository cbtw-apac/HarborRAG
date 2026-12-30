"""The access administration request and response models, with no web framework."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from harborrag_app.operations.schemas.access_admin import (
    GrantCreateRequest,
    GrantPage,
    GroupCreateRequest,
    GroupPage,
    KeyIssuedOut,
    KeyIssueRequest,
    KeyOut,
    KeyPage,
    MemberAddRequest,
    MemberPage,
    UserCreateRequest,
    UserPage,
)
from harborrag_core.schemas.ids import ApiKeyId, GroupId, TenantId, UserId
from harborrag_core.security.access_admin import AdminPage, KeyRecord, UserRecord
from harborrag_core.security.grants import Caller, CallerKind, GrantRole

pytestmark = [pytest.mark.unit, pytest.mark.acl]

RAW_KEY = "hk_synthetic-raw-key-0123456789"
NOW = datetime(2026, 12, 1, tzinfo=UTC)
USER = UserId("usr_" + "a" * 32)
GROUP = GroupId("grp_" + "b" * 32)


def test_user_request_lowercases_the_email() -> None:
    """Mutant killed: an email kept in its typed case, so one person has two spellings."""
    request = UserCreateRequest(email=" HR.User@Example.com ", display_name="Hana Example")

    assert request.email == "hr.user@example.com"


@pytest.mark.parametrize(
    "email", ["no-at-sign", "a@b@c", "@example.com", "x" * 250 + "@example.com"]
)
def test_user_request_rejects_a_bad_email(email: str) -> None:
    """Mutant killed: a validator that lets a malformed or over-long email through."""
    with pytest.raises(ValidationError):
        UserCreateRequest(email=email, display_name="Hana Example")


def test_group_and_member_requests_forbid_extra_fields() -> None:
    """Mutant killed: ``extra="allow"`` on a body."""
    with pytest.raises(ValidationError):
        GroupCreateRequest(name="Hiring", tenant_id="ACME")  # type: ignore[call-arg]  # the point
    with pytest.raises(ValidationError):
        MemberAddRequest(user_id=str(USER), group_id=str(GROUP))  # type: ignore[call-arg]  # the point


def test_grant_request_source_without_project_is_rejected() -> None:
    """Mutant killed: a source grant with no project, which has no parent to check."""
    with pytest.raises(ValidationError, match="source_id needs project_id"):
        GrantCreateRequest(group_id=str(GROUP), source_id="src-1", role=GrantRole.READER)


@pytest.mark.parametrize("extra", [{"all_tenants": True}, {"tenant_id": "OTHER"}])
def test_grant_request_has_no_all_tenants_or_tenant_field(extra: dict[str, object]) -> None:
    """Mutant killed: a schema that can create an ALL grant or name another tenant."""
    with pytest.raises(ValidationError):
        GrantCreateRequest.model_validate(
            {"group_id": str(GROUP), "role": "reader", **extra},
        )
    assert {"all_tenants", "tenant_id"}.isdisjoint(GrantCreateRequest.model_fields)


@pytest.mark.parametrize(
    "owner",
    [{}, {"user_id": str(USER), "group_id": str(GROUP)}],
    ids=["none", "both"],
)
def test_key_request_needs_exactly_one_owner(owner: dict[str, str]) -> None:
    """Mutant killed: a key with no owner, or one that names two."""
    with pytest.raises(ValidationError, match="exactly one"):
        KeyIssueRequest.model_validate({"name": "ci", "expires_in_days": 30, **owner})


@pytest.mark.parametrize("days", [0, 366])
def test_key_request_bounds_the_lifetime(days: int) -> None:
    """Mutant killed: a lifetime outside 1 to 365 days."""
    with pytest.raises(ValidationError):
        KeyIssueRequest(user_id=str(USER), name="ci", expires_in_days=days)


@pytest.mark.parametrize("name", ["Upper", "under_score", "-leading", "has space", "a" * 129])
def test_key_request_refuses_a_name_the_engine_would_refuse(name: str) -> None:
    """Mutant killed: a schema with no name pattern, so the rule shows in no OpenAPI output."""
    with pytest.raises(ValidationError):
        KeyIssueRequest(user_id=str(USER), name=name, expires_in_days=30)


@pytest.mark.parametrize("name", ["a", "ci-runner-2", "0day", "a" * 128])
def test_key_request_accepts_the_names_the_engine_accepts(name: str) -> None:
    """Mutant killed: a name limit under the engine's 128 characters."""
    assert KeyIssueRequest(user_id=str(USER), name=name, expires_in_days=30).name == name


def _record() -> KeyRecord:
    owner = Caller(CallerKind.USER, USER, TenantId("ACME"))
    return KeyRecord(
        key_id=ApiKeyId("k" * 16),
        owner=owner,
        name="ci",
        environment="prod",
        created_at=NOW,
        expires_at=NOW,
        revoked_at=None,
    )


def test_key_list_item_has_no_secret_field() -> None:
    """Mutant killed: reusing ``KeyIssuedOut`` for lists, which would carry a secret."""
    out = KeyOut.from_record(_record())

    assert "secret" not in KeyOut.model_fields
    assert RAW_KEY not in str(out.model_dump())
    assert (out.owner_kind, out.owner_id) == (CallerKind.USER, USER)


def test_key_issued_repr_hides_secret() -> None:
    """Mutant killed: a secret field that prints in a log line."""
    issued = KeyIssuedOut(key_id=ApiKeyId("k" * 16), secret=RAW_KEY, expires_at=NOW)

    assert RAW_KEY not in repr(issued)
    assert issued.model_dump()["secret"] == RAW_KEY


def test_pages_map_items_and_cursor() -> None:
    """Mutant killed: a page that drops the cursor or maps the wrong item type."""
    user = UserRecord(USER, TenantId("ACME"), "hr.user@example.com", "Hana Example")
    page = AdminPage(items=(user,), next_cursor=str(USER))

    for model in (UserPage, MemberPage):
        out = model.from_page(page)
        assert out.next_cursor == str(USER)
        assert out.items[0].user_id == USER
    assert GroupPage.from_page(AdminPage((), None)).items == []
    assert GrantPage.from_page(AdminPage((), None)).next_cursor is None
    assert KeyPage.from_page(AdminPage((_record(),), None)).items[0].name == "ci"
