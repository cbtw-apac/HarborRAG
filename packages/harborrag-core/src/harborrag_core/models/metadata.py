"""Request metadata shared by the chat, embedding and reranking model families.

Each field is an identifier or a pipeline label, never request content. Telemetry sinks
keep only the fields their privacy allow-list names.
"""

from __future__ import annotations

from harborrag_core.base import ExtensibleModel


class ModelRequestMetadata(ExtensibleModel):
    """Carry cross-family model request identity and RAG execution context.

    Attributes:
        request_id: The model request's own ID.
        trace_id: The trace of the request that made the call.
        tenant_id: The tenant the call is made for.
        user_id: The end user behind the call.
        workflow_id: The workflow that made the call.
        collection_name: The vector collection the call serves.
        pipeline_stage: The pipeline step that made the call.
        key_id: The public ID of the HarborRAG key that made the call, never the key.
    """

    request_id: str | None = None
    trace_id: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    workflow_id: str | None = None
    collection_name: str | None = None
    pipeline_stage: str | None = None
    key_id: str | None = None
