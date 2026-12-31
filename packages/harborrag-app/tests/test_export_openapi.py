"""The exported OpenAPI schema is valid, stable JSON with the v2.0.0 surface."""

from __future__ import annotations

import json
from typing import Any

import pytest

from harborrag_app import __version__
from harborrag_app.api.export_openapi import export_openapi
from harborrag_app.operations.contract import OPERATIONS
from harborrag_core.security.access_rules import required_role
from harborrag_core.security.grants import GrantRole

pytestmark = pytest.mark.unit

_ERROR_REF = {"$ref": "#/components/schemas/Error"}
_STANDARD_ERRORS = {"400", "401", "403", "404", "429", "500", "503", "504"}


@pytest.mark.blackbox
@pytest.mark.acl
def test_export_produces_stable_schema_with_the_v2_surface() -> None:
    """Export the v2 surface as stable JSON, each operation marked with its registry access.

    The schema parses and carries the title, the version, exactly the v2 routes and the
    bearer security scheme. Every ``/v1`` operation publishes the class, action and lowest
    grant role of its registry entry. Two exports are byte-identical, so CI can diff them.
    """
    rendered = export_openapi()
    schema = json.loads(rendered)
    assert schema["info"]["title"] == "HarborRAG Control Plane API"
    assert schema["info"]["version"] == __version__
    paths = schema["paths"]
    assert set(paths) == {
        "/healthz",
        "/readyz",
        "/v1/admin/access/explain",
        "/v1/admin/connections",
        "/v1/admin/failures",
        "/v1/admin/failures/retry",
        "/v1/admin/grants",
        "/v1/admin/grants/{grant_id}",
        "/v1/admin/groups",
        "/v1/admin/groups/{group_id}",
        "/v1/admin/groups/{group_id}/members",
        "/v1/admin/groups/{group_id}/members/{user_id}",
        "/v1/admin/ingestions",
        "/v1/admin/ingestions/{ingestion_id}",
        "/v1/admin/ingestions/{ingestion_id}/cancel",
        "/v1/admin/ingestions/{ingestion_id}/documents",
        "/v1/admin/ingestions/{ingestion_id}/events",
        "/v1/admin/ingestions/{ingestion_id}/pause",
        "/v1/admin/ingestions/{ingestion_id}/resume",
        "/v1/admin/ingestions/{ingestion_id}/retry-failures",
        "/v1/admin/keys",
        "/v1/admin/keys/{key_id}",
        "/v1/admin/projects",
        "/v1/admin/projects/{project_id}",
        "/v1/admin/projects/{project_id}/connections/{connection_id}",
        "/v1/admin/projects/{project_id}/connections/{connection_id}/test",
        "/v1/admin/schedules",
        "/v1/admin/schedules/{schedule_id}",
        "/v1/admin/schedules/{schedule_id}/pause",
        "/v1/admin/schedules/{schedule_id}/resume",
        "/v1/admin/schedules/{schedule_id}/trigger",
        "/v1/admin/settings",
        "/v1/admin/settings/schema",
        "/v1/admin/source-types",
        "/v1/admin/users",
        "/v1/chat/completions",
        "/v1/chat/sessions",
        "/v1/chat/sessions/{session_id}/messages",
        "/v1/evidence/{evidence_id}",
        "/v1/me",
        "/v1/projects/{project_id}/connections",
        "/v1/search",
    }
    assert set(paths["/v1/chat/completions"]) == {"post"}
    assert set(paths["/v1/search"]) == {"post"}
    assert set(paths["/v1/evidence/{evidence_id}"]) == {"get"}
    assert set(paths["/v1/chat/sessions"]) == {"get", "post"}
    assert set(paths["/v1/chat/sessions/{session_id}/messages"]) == {"get"}
    for path, item in paths.items():
        for operation in item.values():
            spec = OPERATIONS.get(operation["operationId"])
            if spec is None:
                assert "x-access" not in operation, path
                continue
            assert (operation["x-access"], operation["x-action"], operation["x-min-role"]) == (
                spec.access.route_class,
                spec.access.action,
                required_role(spec.access.action),
            ), path
    assert "HTTPBearer" in schema["components"]["securitySchemes"]
    assert rendered == export_openapi()


@pytest.mark.blackbox
def test_chat_request_examples_are_sendable_as_written() -> None:
    """The docs schema example must be a body a reader can paste and send.

    Every optional field on these requests carries a pattern, so without an
    explicit example the schema generator invents a value for each one. Those
    invented values look plausible and are not: a generated ``project_id`` or
    ``model`` names something that does not exist, so the pasted body fails
    with a 404 or a 422 and the reader blames the endpoint.
    """
    schema = json.loads(export_openapi())
    components = schema["components"]["schemas"]
    fields_naming_absent_resources = {
        "project_id",
        "project_ids",
        "connections",
        "session_id",
        "model",
    }

    for name in ("ChatCompletionRequest", "ChatSessionCreateRequest"):
        examples = components[name].get("examples")
        assert examples, f"{name} must publish a request example"
        for example in examples:
            unsendable = fields_naming_absent_resources & set(example)
            assert not unsendable, (
                f"{name} example must omit {unsendable}: "
                "a generated value there names a resource that does not exist"
            )
            for field, value in example.items():
                assert field in components[name]["properties"], (
                    f"{name} example sets unknown field {field!r}; the request "
                    "forbids extras, so the published example would be rejected"
                )
                if isinstance(value, str):
                    assert value.strip(), f"{name} example field {field!r} is blank"

    for name, required in (("ChatCompletionRequest", {"message"}),):
        example = components[name]["examples"][0]
        assert required <= set(example), f"{name} example omits {required - set(example)}"

    chat_request = components["ChatCompletionRequest"]
    assert "session_id" in chat_request["properties"]

    body = schema["paths"]["/v1/chat/completions"]["post"]["requestBody"]
    examples = body["content"]["application/json"]["examples"]
    assert next(iter(examples)) == "question"
    assert "session_id" not in examples["question"]["value"]
    assert examples["session_question"]["value"]["session_id"].startswith("ses_")


_OPERATION_IDS = {
    ("get", "/v1/me"): "me",
    ("post", "/v1/search"): "search",
    ("get", "/v1/evidence/{evidence_id}"): "read_evidence",
    ("post", "/v1/admin/users"): "create_user",
    ("get", "/v1/admin/users"): "list_users",
    ("post", "/v1/admin/groups"): "create_group",
    ("get", "/v1/admin/groups"): "list_groups",
    ("delete", "/v1/admin/groups/{group_id}"): "delete_group",
    ("post", "/v1/admin/groups/{group_id}/members"): "add_member",
    ("get", "/v1/admin/groups/{group_id}/members"): "list_members",
    ("delete", "/v1/admin/groups/{group_id}/members/{user_id}"): "remove_member",
    ("post", "/v1/admin/grants"): "create_grant",
    ("get", "/v1/admin/grants"): "list_grants",
    ("delete", "/v1/admin/grants/{grant_id}"): "revoke_grant",
    ("post", "/v1/admin/keys"): "issue_key",
    ("get", "/v1/admin/keys"): "list_keys",
    ("delete", "/v1/admin/keys/{key_id}"): "revoke_key",
    ("get", "/v1/admin/access/explain"): "explain_access",
    ("get", "/v1/admin/source-types"): "list_source_types",
    ("get", "/v1/admin/connections"): "list_connections",
    ("get", "/v1/admin/projects/{project_id}/connections/{connection_id}"): "get_connection",
    ("put", "/v1/admin/projects/{project_id}/connections/{connection_id}"): "put_connection",
    ("delete", "/v1/admin/projects/{project_id}/connections/{connection_id}"): "delete_connection",
    ("post", "/v1/admin/projects/{project_id}/connections/{connection_id}/test"): "test_connection",
    ("get", "/v1/admin/projects"): "list_projects",
    ("get", "/v1/admin/projects/{project_id}"): "get_project",
    ("put", "/v1/admin/projects/{project_id}"): "put_project",
    ("delete", "/v1/admin/projects/{project_id}"): "delete_project",
    ("get", "/v1/projects/{project_id}/connections"): "list_searchable_connections",
    ("post", "/v1/admin/ingestions"): "start_ingestion",
    ("get", "/v1/admin/ingestions"): "list_ingestions",
    ("get", "/v1/admin/ingestions/{ingestion_id}"): "get_ingestion",
    ("get", "/v1/admin/ingestions/{ingestion_id}/documents"): "list_ingestion_documents",
    ("get", "/v1/admin/ingestions/{ingestion_id}/events"): "stream_ingestion",
    ("post", "/v1/admin/ingestions/{ingestion_id}/pause"): "pause_ingestion",
    ("post", "/v1/admin/ingestions/{ingestion_id}/resume"): "resume_ingestion",
    ("post", "/v1/admin/ingestions/{ingestion_id}/cancel"): "cancel_ingestion",
    ("post", "/v1/admin/ingestions/{ingestion_id}/retry-failures"): "retry_ingestion_failures",
    ("get", "/v1/admin/failures"): "list_failures",
    ("post", "/v1/admin/failures/retry"): "retry_failures",
    ("get", "/v1/admin/schedules"): "list_schedules",
    ("get", "/v1/admin/schedules/{schedule_id}"): "get_schedule",
    ("post", "/v1/admin/schedules"): "create_schedule",
    ("patch", "/v1/admin/schedules/{schedule_id}"): "patch_schedule",
    ("delete", "/v1/admin/schedules/{schedule_id}"): "delete_schedule",
    ("post", "/v1/admin/schedules/{schedule_id}/pause"): "pause_schedule",
    ("post", "/v1/admin/schedules/{schedule_id}/resume"): "resume_schedule",
    ("post", "/v1/admin/schedules/{schedule_id}/trigger"): "trigger_schedule",
    ("get", "/v1/admin/settings"): "read_settings",
    ("patch", "/v1/admin/settings"): "patch_settings",
    ("get", "/v1/admin/settings/schema"): "settings_schema",
    ("post", "/v1/chat/completions"): "create_chat_completion",
    ("post", "/v1/chat/sessions"): "create_chat_session",
    ("get", "/v1/chat/sessions"): "list_chat_sessions",
    ("get", "/v1/chat/sessions/{session_id}/messages"): "list_conversation_messages",
    ("get", "/healthz"): "healthz",
    ("get", "/readyz"): "readyz",
}


@pytest.fixture(scope="module")
def openapi() -> dict[str, Any]:
    """The exported schema, parsed once for the module."""
    return json.loads(export_openapi())


def test_every_operation_declares_its_role(openapi: dict[str, Any]) -> None:
    """Kills an operation without a lowest role, or one on the legacy ladder (``editor``)."""
    for path, item in openapi["paths"].items():
        if path.startswith("/v1/"):
            for method, operation in item.items():
                assert operation.get("x-min-role") in set(GrantRole), (method, path)


def test_every_error_response_uses_the_shared_error_schema(openapi: dict[str, Any]) -> None:
    """Kills an error response documented without the shared ``Error`` envelope."""
    for path, item in openapi["paths"].items():
        if not path.startswith("/v1/"):
            continue
        for method, operation in item.items():
            responses = operation["responses"]
            assert _STANDARD_ERRORS <= set(responses), (method, path)
            for status, response in responses.items():
                if int(status) >= 400:
                    schema = response["content"]["application/json"]["schema"]
                    assert schema == _ERROR_REF, (method, path, status)


def test_framework_validation_schemas_are_gone(openapi: dict[str, Any]) -> None:
    """Kills FastAPI's own validation error schemas left beside the shared one."""
    schemas = openapi["components"]["schemas"]

    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas
    assert set(schemas["Error"]["required"]) == {"error"}


@pytest.mark.blackbox
def test_operation_ids_are_route_names(openapi: dict[str, Any]) -> None:
    """Kills an operation ID generated from the path instead of the route name."""
    actual = {
        (method, path): operation["operationId"]
        for path, item in openapi["paths"].items()
        for method, operation in item.items()
    }

    assert actual == _OPERATION_IDS
