"""Tool calls as access requests: the tenant only narrows; one map names actions."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.access_rules import Action, required_role
from harborrag_core.security.grants import GrantRole
from harborrag_engine.security import AccessRequest
from harborrag_engine.tools.access_arguments import (
    CALLER_ONLY_TOOLS,
    access_request,
    tool_action,
)
from harborrag_engine.tools.catalog import build_reader_tool_catalog
from harborrag_engine.tools.references import KnowledgeReferenceStore

pytestmark = [pytest.mark.unit, pytest.mark.acl]

_CATALOG = build_reader_tool_catalog(None, KnowledgeReferenceStore())


def test_access_request_without_tenant_names_none() -> None:
    """Kills: defaulting to a configured or ``local`` tenant when the call names none."""
    assert access_request("vector_search", {"query": "q"}) == AccessRequest(Action.SEARCH)


def test_access_request_strips_and_passes_the_named_tenant() -> None:
    """Kills: the argument being ignored, hiding the not-found of a foreign tenant."""
    request = access_request("vector_search", {"query": "q", "tenant_id": " CANARY-TENANT-B "})

    assert request == AccessRequest(Action.SEARCH, TenantId("CANARY-TENANT-B"))


@pytest.mark.parametrize(
    "tenant_id",
    ["", "   ", 7, "x" * 129, "*", " * "],
    ids=["empty", "blank", "number", "too_long", "wildcard", "padded_wildcard"],
)
def test_access_request_rejects_a_malformed_tenant(tenant_id: object) -> None:
    """Kills: ``TenantId("")``, a number, an over-long ID or ``*`` reaching ``check_request``."""
    with pytest.raises(HarborValidationError):
        access_request("vector_search", {"query": "q", "tenant_id": tenant_id})


def test_access_request_ignores_identity_arguments() -> None:
    """Kills: identity read from tool arguments."""
    arguments = {
        "query": "q",
        "user_id": "usr_x",
        "group_id": "grp_y",
        "principal_id": "user:usr_x",
    }

    assert access_request("vector_search", arguments) == AccessRequest(Action.SEARCH)


def test_every_catalog_tool_maps_to_a_reader_action() -> None:
    """Kills: ``list_sources`` mapped to ``VIEW_SOURCES``.

    ``VIEW_SOURCES`` needs the ingestor role, so ``hr.user`` would be forbidden.
    """
    names = [tool.spec.name for tool in _CATALOG if tool.spec.name not in CALLER_ONLY_TOOLS]

    roles = {name: required_role(tool_action(name)) for name in names}

    assert "list_sources" in roles
    assert roles == dict.fromkeys(names, GrantRole.READER)


def test_document_reads_map_to_read_document() -> None:
    """Kills: an action map that sends every tool to ``SEARCH``."""
    actions = {name: tool_action(name) for name in ("fetch_evidence", "get_document_context")}

    assert actions == dict.fromkeys(actions, Action.READ_DOCUMENT)
    assert tool_action("vector_search") is Action.SEARCH


def test_unknown_tool_name_gets_the_reader_check() -> None:
    """Kills: an unknown tool skipping ``check_request`` because it has no action."""
    assert tool_action("custom_probe") is Action.SEARCH


def test_every_data_tool_takes_tenant_as_optional() -> None:
    """Kills: ``tenant_id`` left in a builder's or a reader spec's ``required`` list."""
    data_tools = [
        tool.spec
        for tool in _CATALOG
        if "tenant_id" in tool.spec.input_schema.get("properties", {})
    ]

    assert {spec.name for spec in data_tools} == {
        tool.spec.name for tool in _CATALOG
    } - CALLER_ONLY_TOOLS
    assert [
        spec.name for spec in data_tools if "tenant_id" in spec.input_schema.get("required", [])
    ] == []
