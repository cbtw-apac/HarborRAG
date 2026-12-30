"""The status and error code each leak-matrix cell must answer, by route, target and column.

Each row lists the statuses of ``COLUMNS`` in order: no key, a bad key, hr.user, eng.user,
tenantb.user, acl.admin, nogroup.user, workflow.service, and tenantb.user naming
CANARY-TENANT-A. The rows were derived from the route table of the HTTP leak matrix, then
checked against the live canary world: there the release sink registers each source's
connection and scope, so the connection picker and project-narrowed chat answer 200.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from e2e_target import (
    COLUMNS,
    PROJECT_SOURCES,
    READABLE_SOURCES,
    SCOPE_PICKS,
    Column,
    E2eMode,
    column_key,
)

Row = tuple[int, int, int, int, int, int, int, int, int]
"""One status per column, in the order of ``COLUMNS``."""

ANY_KEY: Row = (401, 401, 200, 200, 200, 200, 200, 200, 404)
"""A reader action with no item named: every valid key in its own tenant gets 200."""
IN_SCOPE: Row = (401, 401, 200, 200, 200, 200, 404, 200, 404)
"""An item each key's grants reach; nogroup.user reaches none and gets the item's 404."""
NOT_FOUND: Row = (401, 401, 404, 404, 404, 404, 404, 404, 404)
"""An item outside every key's grants, or unknown: the same 404 for every valid key."""
CLOSED: Row = (401, 401, 403, 403, 403, 403, 403, 403, 404)
"""Graph search, which is closed: 403 for every valid key in its own tenant."""
OWNER_ONLY: Row = (401, 401, 200, 404, 404, 404, 404, 404, 404)
"""hr.user's own chat session: every other key, the tenant admin included, gets 404."""


def _admin(admin_status: int) -> Row:
    """Return the row of a tenant-checked admin route whose admin cell is ``admin_status``.

    The key check refuses every reader that a grant brings into the tenant with 403, and
    a key with no grant there, or one naming another tenant, with 404.
    """
    return (401, 401, 403, 403, 403, admin_status, 404, 403, 404)


def _public(status: int) -> Row:
    """Return the row of a public route, which answers every caller alike."""
    return (status, status, status, status, status, status, status, status, status)


EXPECTED_STATUS: Mapping[tuple[str, str], Row] = MappingProxyType(
    {
        ("healthz", "plain"): _public(200),
        ("readyz", "plain"): _public(503),
        ("_redirect_root", "plain"): _public(307),
        ("openapi", "plain"): _public(200),
        ("swagger_ui_html", "plain"): _public(200),
        ("swagger_ui_redirect", "plain"): _public(200),
        ("me", "plain"): ANY_KEY,
        ("search", "whole"): ANY_KEY,
        ("search", "in_scope"): IN_SCOPE,
        ("search", "out_of_scope"): NOT_FOUND,
        ("search", "unknown"): NOT_FOUND,
        ("search", "graph"): CLOSED,
        ("read_evidence", "in_scope"): IN_SCOPE,
        ("read_evidence", "out_of_scope"): NOT_FOUND,
        ("read_evidence", "unknown"): NOT_FOUND,
        ("list_searchable_connections", "in_scope"): IN_SCOPE,
        ("list_searchable_connections", "out_of_scope"): NOT_FOUND,
        ("list_searchable_connections", "unknown"): NOT_FOUND,
        ("create_chat_completion", "whole"): ANY_KEY,
        ("create_chat_completion", "in_scope"): IN_SCOPE,
        ("create_chat_completion", "out_of_scope"): NOT_FOUND,
        ("create_chat_completion", "graph"): CLOSED,
        ("create_chat_session", "unknown"): NOT_FOUND,
        ("list_chat_sessions", "plain"): ANY_KEY,
        ("list_conversation_messages", "hr_session"): OWNER_ONLY,
        ("list_conversation_messages", "unknown"): NOT_FOUND,
        ("create_user", "duplicate"): _admin(409),
        ("list_users", "plain"): _admin(200),
        ("create_group", "duplicate"): _admin(409),
        ("list_groups", "plain"): _admin(200),
        ("delete_group", "unknown"): _admin(404),
        ("add_member", "duplicate"): _admin(409),
        ("list_members", "plain"): _admin(200),
        ("remove_member", "unknown"): _admin(404),
        ("create_grant", "duplicate"): (401, 401, 404, 403, 403, 409, 404, 403, 404),
        ("list_grants", "plain"): _admin(200),
        ("revoke_grant", "unknown"): NOT_FOUND,
        ("issue_key", "unknown_owner"): _admin(422),
        ("list_keys", "plain"): _admin(200),
        ("revoke_key", "unknown"): _admin(404),
        ("explain_access", "plain"): _admin(200),
        ("list_source_types", "plain"): _admin(200),
        ("list_connections", "plain"): _admin(200),
        ("get_connection", "in_scope"): _admin(200),
        ("get_connection", "other_tenant"): _admin(404),
        ("put_connection", "bad_body"): _admin(422),
        ("delete_connection", "unknown"): _admin(404),
        ("test_connection", "unknown"): _admin(404),
        ("list_projects", "plain"): _admin(200),
        ("get_project", "in_scope"): _admin(200),
        ("get_project", "other_tenant"): _admin(404),
        ("put_project", "if_match_unknown"): _admin(412),
        ("delete_project", "unknown"): _admin(404),
        ("start_ingestion", "unknown_connection"): _admin(422),
        ("list_ingestions", "plain"): _admin(200),
        ("get_ingestion", "unknown"): _admin(404),
        ("list_ingestion_documents", "unknown"): _admin(404),
        ("stream_ingestion", "unknown"): _admin(404),
        ("pause_ingestion", "unknown"): _admin(404),
        ("resume_ingestion", "unknown"): _admin(404),
        ("cancel_ingestion", "unknown"): _admin(404),
        ("retry_ingestion_failures", "unknown"): _admin(404),
        ("list_failures", "plain"): _admin(200),
        ("retry_failures", "empty_filter"): _admin(409),
        ("list_schedules", "plain"): _admin(200),
        ("get_schedule", "unknown"): _admin(404),
        ("create_schedule", "unknown_connection"): _admin(404),
        ("patch_schedule", "unknown"): _admin(404),
        ("delete_schedule", "unknown"): _admin(404),
        ("pause_schedule", "unknown"): _admin(404),
        ("resume_schedule", "unknown"): _admin(404),
        ("trigger_schedule", "unknown"): _admin(404),
        ("read_settings", "plain"): _admin(200),
        ("patch_settings", "dry_run"): _admin(200),
        ("settings_schema", "plain"): _admin(200),
    }
)
"""The status of every cell, by route name and target, one per column.

``create_grant`` and ``revoke_grant`` leave the target to their use case: hr.user does not
reach the technical source the duplicate grant names, so it gets 404, and an unknown grant
is 404 for every key. ``readyz`` answers 503 in process, where Temporal is a closed port.
"""
STACK_STATUS: Mapping[tuple[str, str], Row] = MappingProxyType({("readyz", "plain"): _public(200)})
"""Rows that differ on a healthy stack."""
USE_CASE_CODES: Mapping[tuple[str, str], str] = MappingProxyType(
    {
        ("create_user", "duplicate"): "already_exists",
        ("create_group", "duplicate"): "already_exists",
        ("add_member", "duplicate"): "already_exists",
        ("create_grant", "duplicate"): "already_exists",
        ("issue_key", "unknown_owner"): "reference_not_found",
        ("put_connection", "bad_body"): "validation_error",
        ("put_project", "if_match_unknown"): "precondition_failed",
        ("start_ingestion", "unknown_connection"): "reference_not_found",
        ("retry_failures", "empty_filter"): "invalid_state",
        ("create_schedule", "unknown_connection"): "not_found",
    }
)
"""The error code of each probed safe request that runs its use case as the tenant admin."""
_STATUS_CODES: Mapping[int, str] = MappingProxyType(
    {401: "unauthenticated", 403: "forbidden", 404: "not_found"}
)
PUBLIC_ROUTES_IN_MATRIX = frozenset(
    {"healthz", "readyz", "_redirect_root", "openapi", "swagger_ui_html", "swagger_ui_redirect"}
)


def expected_status(operation: str, variant: str, column: Column, mode: E2eMode) -> int:
    """Return the status one cell must answer on the given target.

    Args:
        operation: The route name.
        variant: The target of the request.
        column: Who sends it.
        mode: In process or on a stack.

    Returns:
        The HTTP status.
    """
    rows = STACK_STATUS if mode is E2eMode.STACK else {}
    row = rows.get((operation, variant)) or EXPECTED_STATUS[(operation, variant)]
    return row[COLUMNS.index(column)]


def expected_code(operation: str, variant: str, status: int) -> str | None:
    """Return the error code a cell's envelope must hold, or ``None`` when it has none.

    Args:
        operation: The route name.
        variant: The target of the request.
        status: The cell's expected status.

    Returns:
        The code, or ``None`` for a success and for every public route.
    """
    if status < 400 or operation in PUBLIC_ROUTES_IN_MATRIX:
        return None
    if status == 403 and variant == "graph":
        return "graph_search_closed"
    return _STATUS_CODES.get(status) or USE_CASE_CODES[(operation, variant)]


@dataclass(frozen=True)
class SourceRule:
    """Where a success body's hits, citations or connections may and must come from.

    Attributes:
        allowed: Source keys every result must come from.
        required: Source keys some result must come from; equal to ``allowed`` when the
            body must hold exactly those sources.
    """

    allowed: frozenset[str]
    required: frozenset[str] = frozenset()


CONTENT_ROUTES = frozenset(
    {
        "search",
        "read_evidence",
        "create_chat_completion",
        "list_conversation_messages",
        "list_searchable_connections",
    }
)
"""The routes whose success body names sources, as passages, citations or connections."""


def expected_sources(operation: str, variant: str, column: Column) -> SourceRule | None:
    """Return the sources one success cell's body may and must come from, or ``None``.

    A whole-scope search returns every source the key reads; a search or a read narrowed
    to one source returns that source alone; the picker lists exactly the project's
    sources the key reads; chat and the session's stored answer cite only what the key
    reads, the session's answer citing the EMPLOYEES canary it was asked about.

    Args:
        operation: The route name.
        variant: The target of the request.
        column: Who sends it.

    Returns:
        The rule, or ``None`` for a route or column whose success names no source.
    """
    key = column_key(column)
    if operation not in CONTENT_ROUTES or key is None:
        return None
    readable = READABLE_SOURCES[key]
    pick = SCOPE_PICKS[column]
    in_project = readable & PROJECT_SOURCES[pick.project]
    match (operation, variant):
        case ("search", "whole"):
            return SourceRule(readable, readable)
        case ("search" | "read_evidence", "in_scope"):
            named = readable & {pick.source}
            return SourceRule(named, named)
        case ("list_searchable_connections", "in_scope"):
            return SourceRule(in_project, in_project)
        case ("create_chat_completion", "in_scope"):
            return SourceRule(in_project)
        case ("list_conversation_messages", "hr_session"):
            return SourceRule(readable, frozenset({"employees"}))
        case _:
            return SourceRule(readable)
