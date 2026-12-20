"""Canonical shared reader-tool catalog and service binding.

The catalog builds every reader tool, closed ones included, so configuration that names
a closed tool keeps loading. Serving a tool from ``CLOSED_UNDER_ACL`` is the
transport's job to refuse.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from harborrag_engine.tools.references import KnowledgeReferenceStore

from .base import BaseTool
from .describe_graph import DescribeGraphTool
from .document_tools import ListDocumentsTool
from .find_entities import FindEntitiesTool
from .graph_search import GraphPathSearchTool, GraphSubgraphSearchTool, GraphTripletSearchTool
from .reader_tools import FetchEvidenceTool, GetDocumentContextTool, ResolveGraphNodesTool
from .source_list_tool import ListSourcesTool
from .vector_search import VectorSearchTool
from .whoami import WhoAmITool

if TYPE_CHECKING:
    from harborrag_core.ports.reader import ReaderServices

CLOSED_UNDER_ACL: frozenset[str] = frozenset(
    {
        "describe_graph",
        "graph_triplet_search",
        "graph_subgraph_search",
        "graph_path_search",
        "resolve_graph_nodes",
        "find_entities",
        "list_documents",
    }
)
"""Reader tools that are neither listed nor run until the graph filter lands.

Their reads cannot yet be cut to the caller's grants.
"""


def build_reader_tool_catalog(
    runtime: ReaderServices | None,
    references: KnowledgeReferenceStore,
) -> list[BaseTool]:
    """Build every reader tool in its stable discovery order, ``whoami`` last.

    Args:
        runtime: Reader services the tools read through, or ``None`` for unconfigured
            tools.
        references: Knowledge references the tools share.

    Returns:
        The tools, the ones in ``CLOSED_UNDER_ACL`` included.
    """
    retrieval = getattr(runtime, "retrieval", None)
    knowledge = getattr(runtime, "knowledge", None)
    graph = getattr(runtime, "graph", None)
    retrieval_runtime = runtime if retrieval is None else None
    knowledge_runtime = runtime if knowledge is None else None
    graph_runtime = runtime if graph is None else None
    return [
        VectorSearchTool(runtime=retrieval_runtime, reader=retrieval),
        FetchEvidenceTool(runtime=knowledge_runtime, knowledge=knowledge, references=references),
        GetDocumentContextTool(
            runtime=knowledge_runtime, knowledge=knowledge, references=references
        ),
        ListSourcesTool(runtime=knowledge_runtime, knowledge=knowledge, references=references),
        DescribeGraphTool(),
        GraphTripletSearchTool(runtime=graph_runtime, graph_reader=graph),
        GraphSubgraphSearchTool(runtime=graph_runtime, graph_reader=graph),
        GraphPathSearchTool(runtime=graph_runtime, graph_reader=graph),
        ResolveGraphNodesTool(
            runtime=knowledge_runtime, knowledge=knowledge, references=references
        ),
        ListDocumentsTool(runtime=knowledge_runtime, knowledge=knowledge, references=references),
        FindEntitiesTool(runtime=retrieval_runtime, retrieval=retrieval, references=references),
        WhoAmITool(),
    ]
