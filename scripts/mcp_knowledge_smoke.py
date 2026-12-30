#!/usr/bin/env python3
"""Smoke check of the MCP reader workflow, run in process for one HarborRAG key.

It calls whoami, list_sources, vector_search and fetch_evidence through the audited
registry, as the key's MCP client would. It reads its settings only from the process
environment, so export the deployment's HARBORRAG_* settings first. The key comes from
HARBORRAG_MCP_API_KEY in the environment, never from an argument, and is never printed.
Run it only against a throwaway stack: it connects the stores and models its HARBORRAG_*
settings name.

Typical usage example:

    uv run python scripts/mcp_knowledge_smoke.py --query "How do I ingest a local folder?"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

from pydantic import SecretStr

from harborrag_mcp_server.audit import DEFAULT_AUDIT_PATH, McpAuditLog
from harborrag_mcp_server.configuration.launch import API_KEY_VARIABLE
from harborrag_mcp_server.server import McpServer
from harborrag_runtime.composition.readers import open_reader_application
from harborrag_runtime.config.settings import RuntimeSettings

_TOP_K = 5
"""The hits ``vector_search`` returns, each read again with ``fetch_evidence``."""
_COUNTED_FIELDS = ("results", "items", "sources", "group_ids", "grants")
"""The list fields of the four answers whose lengths ``--compact`` prints."""
_IDENTITY_FIELDS = ("tenant_id", "caller_kind")
"""The ``whoami`` fields ``--compact`` prints as they are: IDs, never a key or a name."""
_MISSING_KEY_EXIT = 2
"""The exit status when ``HARBORRAG_MCP_API_KEY`` is unset."""


def _arguments() -> argparse.Namespace:
    """Parse the command line; ``--help`` shows the module docstring."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--tenant", help="Tenant to read, within the key's grants; defaults to the key's own."
    )
    parser.add_argument("--query", required=True, help="Evidence search question.")
    parser.add_argument(
        "--compact", action="store_true", help="Print the caller's IDs and result counts only."
    )
    return parser.parse_args()


async def _run(arguments: argparse.Namespace, key: SecretStr) -> dict[str, object]:
    """Call the four reader tools for the caller ``key`` resolves to.

    Args:
        arguments: The parsed command line.
        key: The HarborRAG key the calls run for.

    Returns:
        Each tool's answer, by step name.
    """
    runtime = open_reader_application(RuntimeSettings())
    audit_path = Path(os.environ.get("HARBORRAG_MCP_AUDIT_PATH", DEFAULT_AUDIT_PATH))
    server = McpServer(
        invoker=runtime.invoker,
        references=runtime.references,
        access=runtime.access,
        audit=McpAuditLog(path=audit_path),
    )
    tenant = {"tenant_id": arguments.tenant} if arguments.tenant else {}
    output: dict[str, object] = {}
    try:
        await runtime.start()
        caller = await runtime.access.context_for_key(key.get_secret_value())
        output["caller"] = await server.call_tool("whoami", {}, caller=caller)
        output["sources"] = await server.call_tool("list_sources", tenant, caller=caller)
        search = await server.call_tool(
            "vector_search", {**tenant, "query": arguments.query, "top_k": _TOP_K}, caller=caller
        )
        output["search"] = search
        selectors = _evidence_selectors(search)
        if selectors:
            output["evidence"] = await server.call_tool(
                "fetch_evidence", {**tenant, "items": selectors}, caller=caller
            )
        return output
    finally:
        await runtime.aclose()


def _evidence_selectors(search: Mapping[str, object]) -> list[dict[str, str]]:
    """Return a ``fetch_evidence`` item for each search hit, with its expected versions."""
    results = search.get("results")
    if not isinstance(results, list):
        return []
    selectors = []
    for raw in results:
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
            continue
        selector = {"chunk_id": raw["id"]}
        metadata = raw.get("metadata")
        if isinstance(metadata, dict):
            _copy_string(metadata, selector, "document_id", "expected_document_id")
            _copy_string(metadata, selector, "document_version_id", "expected_document_version_id")
        selectors.append(selector)
    return selectors


def _copy_string(
    source: Mapping[str, object], target: dict[str, str], source_key: str, target_key: str
) -> None:
    """Copy ``source[source_key]`` to ``target[target_key]`` when it is a string."""
    value = source.get(source_key)
    if isinstance(value, str):
        target[target_key] = value


def _compact(result: Mapping[str, object]) -> dict[str, object]:
    """Reduce each answer to its ``ok`` flag, its identity IDs and the length of each list.

    The ``whoami`` answer keeps its tenant and caller kind, so a key from the wrong tenant
    shows. Its groups and grants are counted, never listed.

    Args:
        result: Each tool's answer, by step name.

    Returns:
        The reduced answers, by step name.
    """
    output: dict[str, object] = {}
    for name, raw in result.items():
        if not isinstance(raw, dict):
            continue
        item: dict[str, object] = {"ok": raw["ok"]} if "ok" in raw else {}
        item.update({field: raw[field] for field in _IDENTITY_FIELDS if field in raw})
        for field in _COUNTED_FIELDS:
            values = raw.get(field)
            if isinstance(values, list):
                item[f"{field}_count"] = len(values)
        output[name] = item
    return output


def main() -> int:
    """Run the workflow for the key in the environment and print each answer as JSON.

    Returns:
        0 once the answers are printed, or 2 when the key variable is unset.
    """
    arguments = _arguments()
    key = SecretStr(os.environ.get(API_KEY_VARIABLE, "").strip())
    if not key.get_secret_value():
        print(f"set {API_KEY_VARIABLE} to a HarborRAG key in this environment", file=sys.stderr)
        return _MISSING_KEY_EXIT
    result = asyncio.run(_run(arguments, key))
    print(json.dumps(_compact(result) if arguments.compact else result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
