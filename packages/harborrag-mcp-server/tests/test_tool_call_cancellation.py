"""A cancelled tool call still leaves one attempt and one completion on the audit trail."""

from __future__ import annotations

import asyncio
import threading

import pytest
from acl_support import RecordingAccessTelemetry, canary_access, reader_context

from harborrag_core.security.grants import CallerAccess
from harborrag_engine.security import AccessDecision, AccessRequest
from harborrag_engine.tools.base import BaseTool, ToolSpec
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.server.server import McpServer

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

ATTEMPTED = "tool_invocation_attempted"
COMPLETED = "tool_invocation_completed"
_WAIT_SECONDS = 5.0


class _GatedTool(BaseTool):
    """A tool that waits for ``release`` when it is built closed, and answers at once if not."""

    spec = ToolSpec("gated", "Wait until the test releases it.", output_schema={"type": "object"})

    def __init__(self, *, waits: bool) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        if not waits:
            self.release.set()

    async def call(self, arguments, *, principal_id):
        self.entered.set()
        await self.release.wait()
        return {"ok": True}


class _HeldAudit(McpAuditLog):
    """An audit trail whose write of one line, its start or its finish, the test holds.

    Args:
        held: The method to hold, ``start`` or ``finish``.
    """

    def __init__(self, held: str) -> None:
        super().__init__()
        self.held = held
        self.entered = threading.Event()
        self.release = threading.Event()

    def _hold(self, method: str) -> None:
        if method == self.held:
            self.entered.set()
            assert self.release.wait(_WAIT_SECONDS)

    def start(self, *args, **kwargs) -> str:
        self._hold("start")
        return super().start(*args, **kwargs)

    def finish(self, *args, **kwargs) -> None:
        self._hold("finish")
        super().finish(*args, **kwargs)


class _UnclosableAudit(McpAuditLog):
    """An audit trail that cannot record how an attempt ended."""

    def finish(self, *_: object, **__: object) -> None:
        raise OSError("disk full")


@pytest.mark.parametrize(
    ("held", "outcome", "error"),
    [("start", "error", "CancelledError"), ("finish", "success", None)],
)
async def test_a_call_cancelled_during_an_audit_write_gets_one_completion_line(
    held: str, outcome: str, error: str | None
) -> None:
    """The write runs to its end, the trail is closed once, and the cancellation goes on.

    Kills: an attempt whose write was abandoned, left with no completion; and a completion
    written again as an error after the first one reached the trail.
    """
    audit = _HeldAudit(held)
    tool = _GatedTool(waits=False)
    server = McpServer(tools=[tool], audit=audit)
    call = asyncio.create_task(server.call_tool("gated", context=reader_context("tenant-1")))
    assert await asyncio.to_thread(audit.entered.wait, _WAIT_SECONDS)

    call.cancel()
    await asyncio.sleep(0)
    call.cancel()
    await asyncio.sleep(0)
    audit.release.set()
    with pytest.raises(asyncio.CancelledError):
        await call

    [attempt, completion] = audit.entries
    assert (attempt["event"], completion["event"]) == (ATTEMPTED, COMPLETED)
    assert attempt["invocation_id"] == completion["invocation_id"]
    assert (completion["outcome"], completion.get("error_type")) == (outcome, error)
    assert tool.entered.is_set() == (held == "finish")


async def test_an_audit_failure_never_replaces_a_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cancelled call whose audit line cannot be closed still ends cancelled, and says so.

    Kills: the audit failure raised in the cancellation's place, which the event loop and
    the call's metrics then read as a failed call.
    """
    tool = _GatedTool(waits=True)
    server = McpServer(tools=[tool], audit=_UnclosableAudit())
    call = asyncio.create_task(server.call_tool("gated", context=reader_context("tenant-1")))
    await asyncio.wait_for(tool.entered.wait(), _WAIT_SECONDS)

    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    assert "mcp_audit_write_failed" in caplog.text
    assert "disk full" not in caplog.text


async def test_a_call_cancelled_during_its_access_check_is_not_recorded_as_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call cancelled before its access check decided is recorded as unavailable.

    Kills: the caller noted before the check read as a decision to let the call through.
    """
    access = canary_access()
    records = RecordingAccessTelemetry()
    server = McpServer(audit=McpAuditLog(), access=access.service, access_telemetry=records)
    caller = await access.service.context_for_key(access.keys["hr.user"])
    checking = asyncio.Event()

    async def never_answers(_: CallerAccess, __: AccessRequest) -> None:
        checking.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(access.service, "_decide", never_answers)
    call = asyncio.create_task(server.call_tool("vector_search", {"query": "q"}, caller=caller))
    await asyncio.wait_for(checking.wait(), _WAIT_SECONDS)

    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    assert [record.decision for record in records.records] == [AccessDecision.UNAVAILABLE]
