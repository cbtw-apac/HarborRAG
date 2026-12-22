"""Turn a failure inside a tool into a fixed client text and a log line without its message.

A tool's error message can quote a credential, a store address or the corpus text it read.
FastMCP writes an escaping exception's message, and those of its causes, to its log and to
its span. So every tool handler raises ``masked_failure`` in its place, ``from None``.
"""

from __future__ import annotations

import logging
import traceback
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp.exceptions import ToolError

logger = logging.getLogger("harborrag.mcp.server.failures")


def masked_failure(tool: str, error: BaseException) -> ToolError:
    """Log where ``error`` was raised, and return the error a client gets instead of it.

    Args:
        tool: The tool that failed, as the server registered it.
        error: The failure.

    Returns:
        A ``ToolError`` that names only the tool. Raise it ``from None``, so the failure's
        own message does not travel along as its cause.
    """
    from fastmcp.exceptions import ToolError

    log_tool_failure(tool, error)
    return ToolError(f"Error calling tool {tool!r}")


def log_tool_failure(tool: str, error: BaseException) -> None:
    """Log a tool's failure with its type and where it was raised, without any message.

    Args:
        tool: The tool that failed, as the server registered it, or ``unknown``. It is logged
            as given, so pass a name a caller typed through ``McpServer.tool_label``.
        error: The failure.
    """
    logger.error(
        "MCP tool %s failed with %s\n%s", tool, type(error).__name__, _message_free_traceback(error)
    )


def _message_free_traceback(error: BaseException) -> str:
    """Say where ``error`` and the errors behind it were raised, without their messages."""
    sections: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames = "".join(traceback.format_tb(current.__traceback__))
        sections.append(f"{type(current).__name__} raised at:\n{frames}")
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return "\n".join(sections).rstrip()
