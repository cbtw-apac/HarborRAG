"""Chat, embedding and rerank clients, their configuration and shared runtime.

Every name loads from its defining module on first access, so importing this
package needs neither LiteLLM nor Redis nor PyYAML. Runtime imports models only
from this package.

Start from: AsyncHarborChatClient, HarborEmbedClient, HarborRerankingClient,
ModelClientConfig.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from harborrag_adapters.models.chat.async_client import AsyncHarborChatClient
    from harborrag_adapters.models.chat.configs import HarborChatClientConfig
    from harborrag_adapters.models.chat.factory import ChatClientFactory
    from harborrag_adapters.models.chat.schemas import ChatClientDependencies
    from harborrag_adapters.models.embed.client import HarborEmbedClient
    from harborrag_adapters.models.embed.configs import (
        HarborEmbedClientConfig,
        HarborEmbedModelConfig,
    )
    from harborrag_adapters.models.rerank.client import HarborRerankingClient
    from harborrag_adapters.models.rerank.configs import HarborRerankClientConfig
    from harborrag_adapters.models.runtime.config import ModelClientConfig
    from harborrag_adapters.models.runtime.environment import (
        catalog_has_rerank_model,
        expand_environment,
        require_set_variables,
    )
    from harborrag_adapters.models.runtime.lifecycle import ResourceOwnership
    from harborrag_adapters.models.runtime.loading import load_config_document
    from harborrag_adapters.models.runtime.security import SecretReference
    from harborrag_adapters.models.runtime.telemetry import TelemetryDispatcher
    from harborrag_adapters.models.runtime.telemetry_adapters import (
        LangfuseTelemetry,
        OpenTelemetryTelemetry,
    )

__all__ = [
    "AsyncHarborChatClient",
    "ChatClientDependencies",
    "ChatClientFactory",
    "HarborChatClientConfig",
    "HarborEmbedClient",
    "HarborEmbedClientConfig",
    "HarborEmbedModelConfig",
    "HarborRerankClientConfig",
    "HarborRerankingClient",
    "LangfuseTelemetry",
    "ModelClientConfig",
    "OpenTelemetryTelemetry",
    "ResourceOwnership",
    "SecretReference",
    "TelemetryDispatcher",
    "catalog_has_rerank_model",
    "expand_environment",
    "load_config_document",
    "require_set_variables",
]

_EXPORT_MODULES = {
    "AsyncHarborChatClient": "harborrag_adapters.models.chat.async_client",
    "ChatClientDependencies": "harborrag_adapters.models.chat.schemas",
    "ChatClientFactory": "harborrag_adapters.models.chat.factory",
    "HarborChatClientConfig": "harborrag_adapters.models.chat.configs",
    "HarborEmbedClient": "harborrag_adapters.models.embed.client",
    "HarborEmbedClientConfig": "harborrag_adapters.models.embed.configs",
    "HarborEmbedModelConfig": "harborrag_adapters.models.embed.configs",
    "HarborRerankClientConfig": "harborrag_adapters.models.rerank.configs",
    "HarborRerankingClient": "harborrag_adapters.models.rerank.client",
    "LangfuseTelemetry": "harborrag_adapters.models.runtime.telemetry_adapters",
    "ModelClientConfig": "harborrag_adapters.models.runtime.config",
    "OpenTelemetryTelemetry": "harborrag_adapters.models.runtime.telemetry_adapters",
    "ResourceOwnership": "harborrag_adapters.models.runtime.lifecycle",
    "SecretReference": "harborrag_adapters.models.runtime.security",
    "TelemetryDispatcher": "harborrag_adapters.models.runtime.telemetry",
    "catalog_has_rerank_model": "harborrag_adapters.models.runtime.environment",
    "expand_environment": "harborrag_adapters.models.runtime.environment",
    "load_config_document": "harborrag_adapters.models.runtime.loading",
    "require_set_variables": "harborrag_adapters.models.runtime.environment",
}


def __getattr__(name: str) -> object:
    """Import a lazily exported name from its defining module.

    The value is read on every access and never cached here, so a patched
    defining module stays visible to callers that import inside a function.
    """
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_name), name)


def __dir__() -> list[str]:
    """Include lazy exports in interactive discovery."""
    return sorted(set(globals()) | set(__all__))
