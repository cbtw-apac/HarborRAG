"""Response model of ``GET /v1/me``; importable without FastAPI.

The body is the core ``CallerSummary``, so the MCP ``whoami`` tool returns the same JSON.
"""

from __future__ import annotations

from harborrag_core.contracts.access import CallerSummary

MeOut = CallerSummary
"""The route's response model under its local name."""
