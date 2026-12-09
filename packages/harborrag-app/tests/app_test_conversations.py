"""Conversation route harness: one key per caller, in the DEFAULT tenant unless named."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from app_test_access import AccessFixture
from app_test_fixtures import MockAppService
from fastapi import FastAPI

from harborrag_app.api import app as api_app
from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.settings import ApiSettings
from harborrag_core.base import utc_now
from harborrag_core.ports.conversation import (
    ConversationIdentity,
    ConversationMessage,
)
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.context import AccessScope

CONVERSATIONS = "/v1/chat/sessions"
ALICE = "DEFAULT.reader"
"""Key of one caller; a key's user owns the conversations it creates."""
BOB = "DEFAULT.ingestor"
"""Key of a second caller in the same tenant."""
DEFAULT_READER_FINGERPRINT = AccessScope.whole_tenant(TenantId("DEFAULT")).fingerprint()
"""The scope fingerprint of every DEFAULT role key: each one reads the whole tenant.

An answer stored under it reads back whole to ``ALICE`` and ``BOB``; one stored without
a fingerprint reads back redacted.
"""


def auth(access: AccessFixture, caller: str = ALICE) -> dict[str, str]:
    """Authorization header for one caller."""
    return access.headers(caller)


def identity(
    access: AccessFixture,
    session_id: str,
    caller: str = ALICE,
    *,
    tenant: str = "DEFAULT",
) -> ConversationIdentity:
    """The stored isolation key for one caller's conversation."""
    return ConversationIdentity(
        tenant, access.principal_id(caller), session_id, access.store.user_id(caller)
    )


def message(  # noqa: PLR0913 - one stored message field per argument
    message_id: str,
    role: str = "user",
    content: str = "where is the runbook?",
    *,
    token_count: int | None = None,
    citations_json: str | None = None,
    partial: bool = False,
    access_fingerprint: str | None = None,
) -> ConversationMessage:
    """One stored conversation message."""
    return ConversationMessage(
        message_id=message_id,
        role=role,  # type: ignore[arg-type]  # tests pass the two roles as plain strings
        content=content,
        created_at=utc_now(),
        token_count=token_count,
        citations_json=citations_json,
        partial=partial,
        access_fingerprint=access_fingerprint,
    )


async def seed(  # noqa: PLR0913 - one stored conversation attribute per argument
    access: AccessFixture,
    service: MockAppService,
    session_id: str,
    caller: str = ALICE,
    *,
    title: str | None = None,
    messages: Sequence[ConversationMessage] = (),
    tenant: str = "DEFAULT",
) -> ConversationIdentity:
    """Create one stored conversation, optionally with messages."""
    owner = identity(access, session_id, caller, tenant=tenant)
    await service.conversations.create(owner, title=title)
    if messages:
        await service.conversations.append_messages(owner, tuple(messages))
    return owner


def chat_app(monkeypatch: pytest.MonkeyPatch, service: MockAppService) -> FastAPI:
    """An app over ``service`` whose callers authenticate with the ``access`` fixture's keys."""
    monkeypatch.setattr(api_app, "select_app_service", lambda: (service, "test"))
    return create_fastapi_app(ApiSettings())
