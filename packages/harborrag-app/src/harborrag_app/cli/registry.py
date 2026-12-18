"""Which operation each CLI command calls, and what has no counterpart.

Owns the classification the parity check holds the CLI and HTTP to: every operationId of the
OpenAPI export is a command's operation or HTTP-only, and every command maps to an operation,
is CLI-only or is a hidden legacy stub (``commands.legacy.LEGACY``). Data only; each command
still names its operation when it calls ``run_operation``.

Start from: COMMAND_OPERATIONS, HTTP_ONLY, CLI_ONLY.
"""

from __future__ import annotations

from collections.abc import Mapping

COMMAND_OPERATIONS: Mapping[str, str] = {
    "projects list": "list_projects",
    "projects get": "get_project",
    "projects create": "put_project",
    "projects update": "put_project",
    "projects delete": "delete_project",
    "source-types list": "list_source_types",
    "connections list": "list_connections",
    "connections get": "get_connection",
    "connections create": "put_connection",
    "connections update": "put_connection",
    "connections delete": "delete_connection",
    "connections test": "test_connection",
    "ingestions start": "start_ingestion",
    "ingestions list": "list_ingestions",
    "ingestions get": "get_ingestion",
    "ingestions pause": "pause_ingestion",
    "ingestions resume": "resume_ingestion",
    "ingestions cancel": "cancel_ingestion",
    "ingestions retry-failures": "retry_ingestion_failures",
    "failures list": "list_failures",
    "failures retry": "retry_failures",
    "settings schema": "settings_schema",
    "settings get": "read_settings",
    "settings set": "patch_settings",
    "chat": "create_chat_completion",
}
"""The operationId each command calls, keyed by its path after ``harborrag``."""

ACCESS_ADMIN_REASON = (
    "Access administration is done over HTTP; "
    "the CLI bootstraps the first admin and lists or revokes keys locally"
)
ACCESS_ADMIN_OPERATIONS = (
    "create_user",
    "list_users",
    "create_group",
    "list_groups",
    "delete_group",
    "add_member",
    "list_members",
    "remove_member",
    "create_grant",
    "list_grants",
    "revoke_grant",
    "issue_key",
    "list_keys",
    "revoke_key",
    "explain_access",
)

HTTP_ONLY: Mapping[str, str] = {
    "me": "Describes the presented API key; the CLI acts as the local operator",
    "search": "Searches as the presented key; the CLI chats instead",
    "read_evidence": "Reads a search hit's passage as the presented key; the CLI chats instead",
    "create_chat_session": (
        "Chat sessions belong to the web chat; `chat --session-id` continues one"
    ),
    "list_chat_sessions": "Browsing chat history is a web console view",
    "list_conversation_messages": "Reading back a session's messages is a web console view",
    "list_searchable_connections": "Feeds the chat's connection picker for readers",
    "list_ingestion_documents": "Per-document drill-down of a run is a web console view",
    "stream_ingestion": "Server-sent events for the web console; `ingestions get --watch` polls",
    "list_schedules": "Schedules are managed over HTTP; no `schedules` command yet",
    "get_schedule": "Schedules are managed over HTTP; no `schedules` command yet",
    "create_schedule": "Schedules are managed over HTTP; no `schedules` command yet",
    "patch_schedule": "Schedules are managed over HTTP; no `schedules` command yet",
    "delete_schedule": "Schedules are managed over HTTP; no `schedules` command yet",
    "pause_schedule": "Schedules are managed over HTTP; no `schedules` command yet",
    "resume_schedule": "Schedules are managed over HTTP; no `schedules` command yet",
    "trigger_schedule": "Schedules are managed over HTTP; no `schedules` command yet",
    **dict.fromkeys(ACCESS_ADMIN_OPERATIONS, ACCESS_ADMIN_REASON),
    "healthz": "Liveness probe for the orchestrator",
    "readyz": "Readiness probe for the orchestrator; `doctor` runs the same checks locally",
}
"""Operations with no command, by operationId, with the reason."""

CLI_ONLY: Mapping[str, str] = {
    "me": "Shows the local operator the CLI acts as",
    "doctor": "Checks the local project, configuration and services",
    "settings import": "Writes a settings file as one revision; no HTTP route in v2.0.0",
    "settings export": "Prints the stored overrides as a settings file; no HTTP route in v2.0.0",
    "auth keys list": (
        "The CLI lists keys from the local control database; over HTTP use GET /v1/admin/keys"
    ),
    "auth keys revoke": (
        "The CLI revokes keys in the local control database; over HTTP use "
        "DELETE /v1/admin/keys/{key_id}"
    ),
    "auth bootstrap-admin": "A tenant's first admin comes only from an operator command",
    "labels backfill": "Labels stored points and graph records in place; an operator command",
    "labels verify": (
        "Checks stored points and graph records carry their labels; writes no label and "
        "creates no collection"
    ),
    "acl canary-reset": "Development-stack test data; no HTTP route",
}
"""Commands with no operation, by path after ``harborrag``, with the reason."""
