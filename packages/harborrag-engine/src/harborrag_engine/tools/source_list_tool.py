"""Permission-scoped source discovery MCP tool."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from harborrag_core.contracts.reader import (
    SOURCE_LIST_LIMIT,
    SourceListRequest,
    SourceListResponse,
)
from harborrag_core.contracts.tools import ToolInvocationContext

from .failures import invalid_arguments, tool_failure
from .reader_base import ReaderTool
from .reader_catalog import LIST_SOURCES_SPEC
from .reader_support import cursor_payload, match_cursor_value, source, success
from .retrieval_inputs import access, integer, optional_text, string_list, text

logger = logging.getLogger("harborrag.engine.tools.source_list_tool")


@dataclass(slots=True)
class ListSourcesTool(ReaderTool):
    """List the sources readable by the principal."""

    spec = LIST_SOURCES_SPEC

    async def call(
        self,
        arguments: dict[str, object],
        *,
        principal_id: str,
        context: ToolInvocationContext | None = None,
    ) -> dict[str, object]:
        """Return the readable sources."""
        if context is not None and principal_id != context.access.principal_id:
            raise PermissionError("tool principal does not match invocation context")
        try:
            try:
                tenant_id = text(arguments, "tenant_id")
                source_ids = string_list(arguments, "source_ids")
                connector_types = string_list(arguments, "connector_types")
                stored = self._cursor(arguments, tenant_id, principal_id)
                match_cursor_value(arguments, stored, "source_ids", list(source_ids))
                match_cursor_value(arguments, stored, "connector_types", list(connector_types))
                requested_limit = integer(
                    arguments,
                    "limit",
                    SOURCE_LIST_LIMIT,
                    minimum=1,
                    maximum=SOURCE_LIST_LIMIT,
                )
                match_cursor_value(arguments, stored, "limit", requested_limit)
                source_ids = tuple(stored.get("source_ids", source_ids))
                connector_types = tuple(stored.get("connector_types", connector_types))
                request = SourceListRequest(
                    access(arguments, principal_id),
                    source_ids,
                    connector_types,
                    stored.get("after_source_id"),
                    limit=int(stored.get("limit", requested_limit)),
                    after_labels=_stored_labels(stored),
                )
            except ValueError as exc:
                return invalid_arguments("list_sources", exc, logger)
            response = await self.require_knowledge().list_sources(request)
            next_cursor = self._next_cursor(
                response, tenant_id, principal_id, source_ids, connector_types
            )
            return success(
                response.request_id,
                {
                    "sources": [source(item) for item in response.sources],
                    "next_cursor": next_cursor,
                },
                complete=next_cursor is None,
                reasons=[] if next_cursor is None else ["page_limit"],
            )
        except Exception as exc:  # noqa: BLE001 - the tool's boundary; tool_failure logs it
            return tool_failure("list_sources", exc, logger, "source discovery failed")

    def _cursor(
        self, arguments: dict[str, object], tenant_id: str, principal_id: str
    ) -> dict[str, Any]:
        cursor = optional_text(arguments, "cursor")
        if cursor is None:
            return {}
        value = self.reference_store().resolve(
            cursor, "cursor", tenant_id=tenant_id, principal_id=principal_id
        )
        return cursor_payload(value, "list_sources")

    def _next_cursor(
        self,
        response: SourceListResponse,
        tenant_id: str,
        principal_id: str,
        source_ids: tuple[str, ...],
        connector_types: tuple[str, ...],
    ) -> str | None:
        if not response.has_more or not response.sources:
            return None
        last = response.sources[-1]
        payload = json.dumps(
            {
                "tool": "list_sources",
                "source_ids": list(source_ids),
                "connector_types": list(connector_types),
                "after_source_id": last.source_scope_id,
                "after_labels": [last.labels.project_id, last.labels.source_id]
                if last.labels is not None
                else None,
                "limit": len(response.sources),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return self.reference_store().issue(
            "cursor", payload, tenant_id=tenant_id, principal_id=principal_id
        )


def _stored_labels(stored: dict[str, Any]) -> tuple[str, str] | None:
    """Return the project and source label the cursor stopped at, or ``None`` without one."""
    labels = stored.get("after_labels")
    if labels is None:
        return None
    project_id, source_id = labels
    return str(project_id), str(source_id)
