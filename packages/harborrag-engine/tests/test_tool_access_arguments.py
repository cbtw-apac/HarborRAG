"""Tool calls as access requests: the tenant, projects and sources only narrow."""

from __future__ import annotations

import pytest

from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.security.access_rules import Action, Narrowing, required_role
from harborrag_core.security.grants import GrantRole
from harborrag_engine.security import AccessRequest
from harborrag_engine.security.access_admin_inputs import TENANT_ID_MESSAGE
from harborrag_engine.tools.access_arguments import (
    CALLER_ONLY_TOOLS,
    access_request,
    tool_action,
)
from harborrag_engine.tools.catalog import build_reader_tool_catalog
from harborrag_engine.tools.references import KnowledgeReferenceStore

pytestmark = [pytest.mark.unit, pytest.mark.acl]

_CATALOG = build_reader_tool_catalog(None, KnowledgeReferenceStore())
NARROWING_FIELDS = ["project_ids", "source_ids"]
MALFORMED_LISTS = {
    "empty": [],
    "not_a_list": "canary-project-a",
    "blank_item": ["canary-project-a", "   "],
    "non_string_item": [7],
    "item_over_128": ["x" * 129],
    "over_20": [f"canary-id-{number}" for number in range(21)],
    "duplicates": ["canary-project-a", "canary-project-a"],
    "space": ["src canary"],
    "non_ascii": ["src\u00e7"],
    "padded_over_128": [" " + "x" * 128],
    "nul": ["src\u0000canary"],
    "trailing_newline": ["src_canary_employees\n"],
}
"""Each way a project or source list can be malformed, by test ID."""
ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"
"""The shape of a project or source ID, the same on HTTP and MCP."""


def _malformed(field: str) -> str:
    """Return the one refusal text of a malformed ``field`` list."""
    return (
        f"{field} must be a list of 1 to 20 unique IDs, each 1 to 128 ASCII letters, "
        "digits, '.', '_', ':' or '-', starting with a letter or digit"
    )


def test_access_request_without_tenant_names_none() -> None:
    """Kills: defaulting to a configured or ``local`` tenant when the call names none."""
    assert access_request("vector_search", {"query": "q"}) == AccessRequest(Action.SEARCH)


def test_access_request_passes_the_named_tenant() -> None:
    """Kills: the argument being ignored, hiding the not-found of a foreign tenant."""
    request = access_request("vector_search", {"query": "q", "tenant_id": "CANARY-TENANT-B"})

    assert request == AccessRequest(Action.SEARCH, TenantId("CANARY-TENANT-B"))


@pytest.mark.parametrize(
    ("tenant_id", "message"),
    [
        pytest.param("", "tenant_id must not be empty", id="empty"),
        pytest.param(7, "tenant_id must be a string when provided", id="number"),
        pytest.param("x" * 129, "tenant_id must be at most 128 characters", id="too_long"),
        pytest.param("*", "tenant_id must name one tenant, not *", id="wildcard"),
        pytest.param("   ", TENANT_ID_CHARACTER_MESSAGE, id="blank"),
        pytest.param(" CANARY-TENANT-B", TENANT_ID_CHARACTER_MESSAGE, id="leading_space"),
        pytest.param("CANARY-TENANT-B ", TENANT_ID_CHARACTER_MESSAGE, id="trailing_space"),
        pytest.param(" * ", TENANT_ID_CHARACTER_MESSAGE, id="padded_wildcard"),
        pytest.param("CANARY TENANT-B", TENANT_ID_CHARACTER_MESSAGE, id="inner_space"),
        pytest.param("CANARY-\tTENANT-B", TENANT_ID_CHARACTER_MESSAGE, id="inner_tab"),
        pytest.param("CANARY-TENANT-B\u00a0", TENANT_ID_CHARACTER_MESSAGE, id="no_break_space"),
        pytest.param("CANARY-TENANT-B\u200b", TENANT_ID_CHARACTER_MESSAGE, id="zero_width_space"),
        pytest.param("__platform__", TENANT_ID_MESSAGE, id="platform"),
        pytest.param("Z\u00fcrich", TENANT_ID_MESSAGE, id="non_ascii"),
    ],
)
def test_access_request_rejects_a_malformed_tenant(tenant_id: object, message: str) -> None:
    """Every tenant ID that names no tenant is refused as sent, with the rule's own text.

    Kills: a blank, numeric, over-long, spaced or ``*`` tenant reaching ``check_request``,
    which answers not found for an ID no tenant can hold; a padded tenant stripped and
    searched, where the HTTP API refuses it.
    """
    with pytest.raises(HarborValidationError) as raised:
        access_request("vector_search", {"query": "q", "tenant_id": tenant_id})

    assert str(raised.value) == message


def test_access_request_ignores_identity_arguments() -> None:
    """Kills: identity read from tool arguments."""
    arguments = {
        "query": "q",
        "user_id": "usr_x",
        "group_id": "grp_y",
        "principal_id": "user:usr_x",
    }

    assert access_request("vector_search", arguments) == AccessRequest(Action.SEARCH)


def test_access_request_reads_project_and_source_narrowing() -> None:
    """Kills: the narrowing ignored, so eng.user naming EMPLOYEES gets its whole scope, not not-found."""
    request = access_request(
        "vector_search",
        {"query": "q", "project_ids": ["canary-project-a"], "source_ids": ["src_canary_employees"]},
    )

    assert request == AccessRequest(
        Action.SEARCH,
        narrowing=Narrowing(
            project_ids=frozenset({ProjectId("canary-project-a")}),
            source_ids=frozenset({SourceId("src_canary_employees")}),
        ),
    )


@pytest.mark.parametrize("field", NARROWING_FIELDS)
def test_access_request_accepts_twenty_ids_of_128_characters(field: str) -> None:
    """Kills: a bound one short, which refuses a list the schema advertises as valid."""
    ids = [f"{number:02d}".ljust(128, "x") for number in range(20)]

    request = access_request("vector_search", {"query": "q", field: ids})

    assert getattr(request.narrowing, field) == frozenset(ids)


@pytest.mark.parametrize("field", NARROWING_FIELDS)
@pytest.mark.parametrize("value", list(MALFORMED_LISTS.values()), ids=list(MALFORMED_LISTS))
def test_access_request_rejects_malformed_narrowing(field: str, value: object) -> None:
    """A malformed list gets one fixed message that holds none of the caller's values.

    An empty list is malformed too: leaving the argument out is how a call searches the
    whole scope. An ID is checked as sent, so padding is never stripped away.

    Kills: an unbounded or repeated list reaching ``locate``; an empty list read as no
    narrowing, which searches the whole scope; an ID outside the HTTP ID pattern, such as
    one with a space, a non-ASCII letter or a NUL, reaching ``locate``; a pattern matched
    from the start only, which lets a trailing newline through; a padded ID stripped
    before its length is checked; a message that echoes a caller value.
    """
    with pytest.raises(HarborValidationError) as raised:
        access_request("vector_search", {"query": "q", field: value})

    assert str(raised.value) == _malformed(field)


def test_list_sources_source_ids_are_not_acl_narrowing() -> None:
    """``list_sources`` takes source scope IDs under ``source_ids``; they narrow nothing.

    Kills: narrowing read for every tool, so hr.user filtering ``list_sources`` by a source
    scope it may read answers not found.
    """
    request = access_request("list_sources", {"source_ids": ["canary-employees"]})

    assert request == AccessRequest(Action.SEARCH)


def test_vector_search_schema_declares_the_narrowing_properties() -> None:
    """``vector_search`` advertises both lists with the bounds ``access_request`` enforces.

    Each description also says what an ID outside the grants answers, what leaving the
    list out does, and that an empty list is refused.

    Kills: a schema that advertises an empty list, or an ID outside the HTTP ID pattern,
    as valid, so a client model sends one; a list description that does not name the
    ``list_sources`` labels its IDs come from; and a ``source_ids`` description that says
    less than the ``project_ids`` one.
    """
    (vector_search,) = (tool for tool in _CATALOG if tool.spec.name == "vector_search")
    properties = vector_search.spec.input_schema["properties"]

    for field in NARROWING_FIELDS:
        schema = properties[field]
        assert schema["type"] == "array", field
        assert schema["minItems"] == 1, field
        assert schema["maxItems"] == 20, field
        assert schema["uniqueItems"] is True, field
        assert schema["items"] == {
            "type": "string",
            "minLength": 1,
            "maxLength": 128,
            "pattern": ID_PATTERN,
        }, field
        for rule in ("answers not_found", "search the whole scope", "empty list is refused"):
            assert rule in schema["description"], (field, rule)
    assert "labels.source_id" in properties["source_ids"]["description"]
    assert "labels.project_id" in properties["project_ids"]["description"]
    assert set(NARROWING_FIELDS).isdisjoint(vector_search.spec.input_schema["required"])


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
