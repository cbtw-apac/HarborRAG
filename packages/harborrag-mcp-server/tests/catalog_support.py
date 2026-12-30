"""Shared expected MCP reader catalog: the tools served, and every tool the catalog builds."""

import pytest

CLOSED_UNDER_ACL_REASON = "closed under ACL until the graph filter lands"
"""Skip reason of every test whose subject is a closed tool's behaviour over MCP."""
CLOSED_ON_MCP = pytest.mark.skip(reason=CLOSED_UNDER_ACL_REASON)
"""Skip a test until MCP serves the tool it is about again."""

EXPECTED_READER_TOOLS = [
    "vector_search",
    "fetch_evidence",
    "get_document_context",
    "list_sources",
    "whoami",
]
"""The tools the reader server lists and runs, in discovery order."""

CATALOG_TOOLS = [
    "vector_search",
    "fetch_evidence",
    "get_document_context",
    "list_sources",
    "describe_graph",
    "graph_triplet_search",
    "graph_subgraph_search",
    "graph_path_search",
    "resolve_graph_nodes",
    "list_documents",
    "find_entities",
    "whoami",
]
"""Every tool the catalog builds, closed ones included, which a configuration file may name."""
