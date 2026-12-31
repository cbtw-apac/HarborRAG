"""Low-cardinality connector labels for ingestion metrics."""

from harborrag_adapters.connectors import ConnectorNotFoundError, connector_registry


def connector_metric_label(connector_type: str) -> str:
    """Resolve registered providers and collapse unknown values to ``other``."""

    normalized = connector_type.strip().lower()
    try:
        return connector_registry.canonical_name(normalized)
    except ConnectorNotFoundError:
        return "other"
