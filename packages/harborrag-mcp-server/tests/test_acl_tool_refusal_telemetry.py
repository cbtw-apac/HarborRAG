"""An access refusal is counted as a refused MCP call, and a permission outage as an error."""

from __future__ import annotations

import pytest
from acl_support import RecordingRetrieval, canary_access, mcp_client, served_app
from fastmcp.exceptions import ToolError
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from harborrag_core.contracts.errors import (
    GraphSearchClosedError,
    HarborAuthorizationUnavailableError,
)
from harborrag_core.security.canary_corpus import TENANT_B
from harborrag_engine.tools.vector_search import VectorSearchTool
from harborrag_runtime.observability.mcp_telemetry import McpTelemetry

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

TOOL_CALLS = "harborrag.mcp.tool.calls"
SEARCH = {"query": "q"}


def _bearer(key: str) -> str:
    return f"Bearer {key}"


def _tool_calls(metrics: InMemoryMetricReader) -> dict[tuple[str, str], int]:
    """Return the tool-call counts by tool and status."""
    data = metrics.get_metrics_data()
    if data is None:
        return {}
    return {
        (str(point.attributes["tool"]), str(point.attributes["status"])): int(point.value)
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == TOOL_CALLS
        for point in metric.data.data_points
    }


async def test_access_refusals_count_as_refused_and_outages_as_errors() -> None:
    """A not-found or forbidden refusal is ``refused``, and a permission outage is ``error``.

    The not-found refusal comes from the access check before the tool runs. The forbidden
    refusal and the outage come from inside the tool, as a closed graph and a permission
    store that fails during the search's final check raise them.

    Kills: the status taken from ``is_caller_correctable`` only, which counts every
    refusal as an error against the critical MCP error alert; and every access outcome
    counted as refused, which hides a permission outage from that alert.
    """
    access = canary_access()
    retrieval = RecordingRetrieval()
    app, registry = served_app(access, tools=[VectorSearchTool(reader=retrieval)])
    metrics = InMemoryMetricReader()
    registry.telemetry = McpTelemetry(
        meter=MeterProvider(metric_readers=[metrics]).get_meter("test")
    )

    texts = []
    async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
        async with mcp_client(app, _bearer(access.keys["hr.user"])) as client:
            with pytest.raises(ToolError) as raised:
                await client.call_tool("vector_search", {**SEARCH, "tenant_id": TENANT_B})
            texts.append(str(raised.value))
            for failure in (
                GraphSearchClosedError("graph search is closed"),
                HarborAuthorizationUnavailableError("permission store down"),
            ):
                retrieval.failure = failure
                with pytest.raises(ToolError) as raised:
                    await client.call_tool("vector_search", SEARCH)
                texts.append(str(raised.value))

    assert texts == [
        "not_found: not found",
        "forbidden: forbidden",
        "unavailable: permissions could not be read; retry later",
    ]
    assert _tool_calls(metrics) == {
        ("vector_search", "refused"): 2,
        ("vector_search", "error"): 1,
    }
