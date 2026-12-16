"""The ``whoami`` tool: the caller behind the key, as ``GET /v1/me`` returns it.

The answer comes only from the verified caller on the invocation context, never from
arguments. It is the core ``CallerSummary`` unchanged, so both transports return the same
JSON, IDs only.
"""

from __future__ import annotations

from dataclasses import dataclass

from harborrag_core.contracts.access import CallerSummary
from harborrag_core.contracts.errors import HarborAuthError
from harborrag_core.contracts.tools import BaseTool, ToolBehavior, ToolInvocationContext, ToolSpec
from harborrag_core.security.grants import CallerKind, GrantRole
from harborrag_engine.security.access_service import INVALID_KEY_MESSAGE

WHOAMI_TOOL = "whoami"

_ID: dict[str, object] = {"type": "string", "minLength": 1}
_OPTIONAL_ID: dict[str, object] = {"type": ["string", "null"], "minLength": 1}
_ROLES = [role.value for role in GrantRole]

_GRANT: dict[str, object] = {
    "type": "object",
    "required": [
        "grant_id",
        "group_id",
        "tenant_id",
        "project_id",
        "source_id",
        "all_tenants",
        "role",
    ],
    "properties": {
        "grant_id": _ID,
        "group_id": _ID,
        "tenant_id": _ID,
        "project_id": _OPTIONAL_ID,
        "source_id": _OPTIONAL_ID,
        "all_tenants": {"type": "boolean"},
        "role": {"type": "string", "enum": _ROLES},
    },
    "additionalProperties": False,
}

WHOAMI_OUTPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "required": [
        "principal_id",
        "caller_kind",
        "user_id",
        "key_id",
        "tenant_id",
        "group_ids",
        "grants",
        "role",
    ],
    "properties": {
        "principal_id": _ID,
        "caller_kind": {"type": "string", "enum": [kind.value for kind in CallerKind]},
        "user_id": _OPTIONAL_ID,
        "key_id": _ID,
        "tenant_id": _ID,
        "group_ids": {"type": "array", "items": _ID},
        "grants": {"type": "array", "items": _GRANT},
        "role": {"type": ["string", "null"], "enum": [*_ROLES, None]},
        "legacy_owner": {"type": ["string", "null"]},
    },
    "additionalProperties": False,
}
"""The ``CallerSummary`` JSON schema, inline so a client needs no ``$ref`` support."""

_INPUT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


@dataclass(slots=True)
class WhoAmITool(BaseTool):
    """Describe the caller behind the key; reads no tenant's data.

    Attributes:
        spec: Name, schemas and behaviour of the tool.
    """

    spec = ToolSpec(
        WHOAMI_TOOL,
        (
            "Describe who you are to HarborRAG: your user or service group, your own tenant, "
            "your groups, the grants they hold (tenant, project or source, and role) and your "
            "highest role. Call it with no arguments to learn which tenants, projects and "
            "sources you can search before naming one. It never reads documents."
        ),
        _INPUT_SCHEMA,
        output_schema=WHOAMI_OUTPUT_SCHEMA,
        behavior=ToolBehavior(read_only=True, idempotent=True),
    )

    async def call(
        self,
        arguments: dict[str, object],
        *,
        principal_id: str,
        context: ToolInvocationContext | None = None,
    ) -> dict[str, object]:
        """Return the summary of the caller the transport verified.

        Args:
            arguments: Ignored; the tool takes none.
            principal_id: Ignored; the caller comes from ``context`` only.
            context: The call's identity, holding the verified key holder.

        Returns:
            ``CallerSummary`` as JSON.

        Raises:
            HarborAuthError: No verified key holder is behind the call (``forbidden`` unset).
        """
        del arguments, principal_id
        caller = None if context is None else context.caller
        if caller is None:
            raise HarborAuthError(INVALID_KEY_MESSAGE)
        return CallerSummary.from_access(caller).model_dump(mode="json")
