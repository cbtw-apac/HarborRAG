"""Transport-neutral options for one chat execution."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from harborrag_core.security.grants import CallerAccess
from harborrag_runtime.chat import ChatPrompt
from harborrag_runtime.memory.messages import ChatMode


@dataclass(frozen=True, slots=True)
class ChatExecutionOptions:
    """How one chat turn runs.

    Attributes:
        session_id: The session the turn belongs to; ``None`` asks a one-off question,
            answered without being stored.
        system: The server-owned prompt.
        user_id: The end user who owns the session; ``None`` is the shared ``DEFAULT_USER``.
        access: The caller and grants the request's key resolved to. A turn without one is
            refused before any read; the default exists only for tests that build options.
        model: A logical model already allowed for the tenant; ``None`` is the default.
        mode: ``classic`` checks the request's scope with a model call; ``instant`` does
            not. Both search passages only, never the graph.
        project_ids: The projects a one-off question reads; a session reads its own.
        connections: Connection refs (``<project_id>/<connection_id>``) to narrow to.
        filters: Evidence filters for retrieval.
        streaming: Request incremental model output when consuming live events.
        trace_id: The request's trace id; a new one when ``None``.
    """

    session_id: str | None = None
    system: ChatPrompt | None = None
    user_id: str | None = None
    access: CallerAccess | None = None
    model: str | None = None
    mode: ChatMode = "classic"
    project_ids: tuple[str, ...] = ()
    connections: tuple[str, ...] = ()
    filters: Mapping[str, object] = field(default_factory=dict)
    trace_id: str | None = None
    streaming: bool = True

    @property
    def key_id(self) -> str | None:
        """The public ID of the turn's key, put on its model calls; ``None`` without a caller."""
        return None if self.access is None else str(self.access.key_id)
