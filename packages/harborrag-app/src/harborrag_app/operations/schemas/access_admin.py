"""Request and response schemas of the ``/v1/admin`` access administration operations.

Imports no web framework. A request cannot name a tenant or span all tenants, so an admin
can only change the tenant of the key. A response never carries a key secret except
``KeyIssuedOut``, shown once when the key is issued.
"""

from __future__ import annotations

from datetime import datetime
from typing import Self

from pydantic import Field, field_validator, model_validator

from harborrag_app.operations.schemas.common import ApiModel
from harborrag_core.contracts.access import GrantSummary
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.security.access_admin import (
    MAX_KEY_LIFETIME,
    AccessExplanation,
    AdminPage,
    GroupRecord,
    IssuedKey,
    KeyRecord,
    UserRecord,
    normalize_email,
)
from harborrag_core.security.grants import CallerKind, Grant, GrantRole
from harborrag_engine.security.api_key_service import KEY_NAME_RE

MAX_EMAIL_CHARACTERS = 254
MAX_DISPLAY_NAME_CHARACTERS = 200
MAX_GROUP_NAME_CHARACTERS = 100
MAX_KEY_NAME_CHARACTERS = 128
MAX_ID_CHARACTERS = 128
ID_PATTERN = r"^[^\x00-\x1f\x7f]+$"
"""No control character: PostgreSQL cannot store a NUL, so sent on it reads as an outage."""
MAX_KEY_LIFETIME_DAYS = MAX_KEY_LIFETIME.days


class UserCreateRequest(ApiModel):
    """The body of ``POST /v1/admin/users``."""

    email: str = Field(max_length=MAX_EMAIL_CHARACTERS, description="Stored in lower case")
    display_name: str = Field(min_length=1, max_length=MAX_DISPLAY_NAME_CHARACTERS)

    @field_validator("email")
    @classmethod
    def _normalize(cls, value: str) -> str:
        """Lower-case the email and refuse one that is malformed."""
        return normalize_email(value)


class GroupCreateRequest(ApiModel):
    """The body of ``POST /v1/admin/groups``."""

    name: str = Field(min_length=1, max_length=MAX_GROUP_NAME_CHARACTERS)


class MemberAddRequest(ApiModel):
    """The body of ``POST /v1/admin/groups/{group_id}/members``."""

    user_id: str = Field(min_length=1, max_length=MAX_ID_CHARACTERS, pattern=ID_PATTERN)


class GrantCreateRequest(ApiModel):
    """The body of ``POST /v1/admin/grants``.

    It has no tenant and no all-tenants flag, so it cannot express a grant outside the
    admin's own tenant. Without ``project_id`` the grant covers the whole tenant.
    """

    group_id: str = Field(min_length=1, max_length=MAX_ID_CHARACTERS, pattern=ID_PATTERN)
    project_id: str | None = Field(
        None, min_length=1, max_length=MAX_ID_CHARACTERS, pattern=ID_PATTERN
    )
    source_id: str | None = Field(
        None, min_length=1, max_length=MAX_ID_CHARACTERS, pattern=ID_PATTERN
    )
    role: GrantRole

    @model_validator(mode="after")
    def _source_has_a_project(self) -> Self:
        """Refuse a source with no project."""
        if self.source_id is not None and self.project_id is None:
            raise ValueError("source_id needs project_id")
        return self


class KeyIssueRequest(ApiModel):
    """The body of ``POST /v1/admin/keys``; names a user or a service group, not both."""

    user_id: str | None = Field(
        None, min_length=1, max_length=MAX_ID_CHARACTERS, pattern=ID_PATTERN
    )
    group_id: str | None = Field(
        None, min_length=1, max_length=MAX_ID_CHARACTERS, pattern=ID_PATTERN
    )
    name: str = Field(min_length=1, max_length=MAX_KEY_NAME_CHARACTERS, pattern=KEY_NAME_RE.pattern)
    expires_in_days: int = Field(ge=1, le=MAX_KEY_LIFETIME_DAYS)

    @model_validator(mode="after")
    def _one_owner(self) -> Self:
        """Require exactly one of ``user_id`` and ``group_id``."""
        if (self.user_id is None) == (self.group_id is None):
            raise ValueError("give exactly one of user_id and group_id")
        return self


class UserCreatedOut(ApiModel):
    """The body of ``201`` from ``POST /v1/admin/users``."""

    user_id: str


class GroupCreatedOut(ApiModel):
    """The body of ``201`` from ``POST /v1/admin/groups``."""

    group_id: str


class MembershipOut(ApiModel):
    """The body of ``201`` from ``POST /v1/admin/groups/{group_id}/members``."""

    group_id: str
    user_id: str


class GrantCreatedOut(ApiModel):
    """The body of ``201`` from ``POST /v1/admin/grants``."""

    grant_id: str


class KeyIssuedOut(ApiModel):
    """The body of ``201`` from ``POST /v1/admin/keys``; the only place the secret appears."""

    key_id: str
    secret: str = Field(repr=False, description="The whole key; shown once, never stored")
    expires_at: datetime

    @classmethod
    def from_issued(cls, issued: IssuedKey) -> KeyIssuedOut:
        """Describe a key just issued, with its secret."""
        return cls(key_id=issued.key_id, secret=issued.raw_key, expires_at=issued.expires_at)


class UserOut(ApiModel):
    """One user of the tenant."""

    user_id: str
    email: str
    display_name: str

    @classmethod
    def from_record(cls, record: UserRecord) -> UserOut:
        """Describe a stored user."""
        return cls(user_id=record.user_id, email=record.email, display_name=record.display_name)


class GroupOut(ApiModel):
    """One group of the tenant."""

    group_id: str
    name: str

    @classmethod
    def from_record(cls, record: GroupRecord) -> GroupOut:
        """Describe a stored group."""
        return cls(group_id=record.group_id, name=record.name)


GrantOut = GrantSummary
"""One grant, in the shape ``GET /v1/me`` lists."""


class KeyOut(ApiModel):
    """One key of the tenant, without its secret."""

    key_id: str
    owner_kind: CallerKind
    owner_id: str
    name: str
    environment: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None

    @classmethod
    def from_record(cls, record: KeyRecord) -> KeyOut:
        """Describe a stored key."""
        return cls(
            key_id=record.key_id,
            owner_kind=record.owner.kind,
            owner_id=record.owner.id,
            name=record.name,
            environment=record.environment,
            created_at=record.created_at,
            expires_at=record.expires_at,
            revoked_at=record.revoked_at,
        )


class LabelsOut(ApiModel):
    """The tenant, project and source a document belongs to."""

    tenant_id: str
    project_id: str
    source_id: str

    @classmethod
    def from_labels(cls, labels: SourceLabels) -> LabelsOut:
        """Describe a document's labels."""
        return cls(
            tenant_id=labels.tenant_id, project_id=labels.project_id, source_id=labels.source_id
        )


class ExplainOut(ApiModel):
    """The body of ``GET /v1/admin/access/explain``."""

    allowed: bool
    grant_id: str | None
    labels: LabelsOut

    @classmethod
    def from_explanation(cls, explanation: AccessExplanation) -> ExplainOut:
        """Describe an access decision."""
        return cls(
            allowed=explanation.allowed,
            grant_id=explanation.grant_id,
            labels=LabelsOut.from_labels(explanation.labels),
        )


class UserPage(ApiModel):
    """One page of users."""

    items: list[UserOut]
    next_cursor: str | None

    @classmethod
    def from_page(cls, page: AdminPage[UserRecord]) -> UserPage:
        """Describe a page of stored users."""
        return cls(
            items=[UserOut.from_record(item) for item in page.items], next_cursor=page.next_cursor
        )


class MemberPage(UserPage):
    """One page of the members of a group."""

    @classmethod
    def from_page(cls, page: AdminPage[UserRecord]) -> MemberPage:
        """Describe a page of stored users who belong to one group."""
        return cls(
            items=[UserOut.from_record(item) for item in page.items], next_cursor=page.next_cursor
        )


class GroupPage(ApiModel):
    """One page of groups."""

    items: list[GroupOut]
    next_cursor: str | None

    @classmethod
    def from_page(cls, page: AdminPage[GroupRecord]) -> GroupPage:
        """Describe a page of stored groups."""
        return cls(
            items=[GroupOut.from_record(item) for item in page.items], next_cursor=page.next_cursor
        )


class GrantPage(ApiModel):
    """One page of grants."""

    items: list[GrantOut]
    next_cursor: str | None

    @classmethod
    def from_page(cls, page: AdminPage[Grant]) -> GrantPage:
        """Describe a page of grants."""
        return cls(
            items=[GrantSummary.from_grant(item) for item in page.items],
            next_cursor=page.next_cursor,
        )


class KeyPage(ApiModel):
    """One page of keys, without secrets."""

    items: list[KeyOut]
    next_cursor: str | None

    @classmethod
    def from_page(cls, page: AdminPage[KeyRecord]) -> KeyPage:
        """Describe a page of stored keys."""
        return cls(
            items=[KeyOut.from_record(item) for item in page.items], next_cursor=page.next_cursor
        )
