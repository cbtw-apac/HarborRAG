"""Model-backed entity extraction and description for the optional topology.

Every name loads from its defining module on first access, because extraction
builds on the model clients. Runtime imports topology only from this package.

Start from: LLMEntityExtractor, LLMDescriptionGenerator.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from harborrag_adapters.topology.artifacts import ExtractionArtifacts
    from harborrag_adapters.topology.descriptions import (
        DESCRIPTION_CONTRACT_VERSION,
        DESCRIPTION_MAX_REPAIR_ATTEMPTS,
        DESCRIPTION_PROMPT,
        DescriptionRun,
        LLMDescriptionGenerator,
        description_max_chars,
        description_output_tokens,
        pin_rollup_model,
    )
    from harborrag_adapters.topology.extraction_budget import (
        MAX_PROVIDER_CALLS,
        extraction_operation_key,
    )
    from harborrag_adapters.topology.extractor import (
        LLMEntityExtractor,
        default_extraction_profile,
        extraction_request_budget,
        pinned_configuration,
    )

__all__ = [
    "DESCRIPTION_CONTRACT_VERSION",
    "DESCRIPTION_MAX_REPAIR_ATTEMPTS",
    "DESCRIPTION_PROMPT",
    "DescriptionRun",
    "ExtractionArtifacts",
    "LLMDescriptionGenerator",
    "LLMEntityExtractor",
    "MAX_PROVIDER_CALLS",
    "default_extraction_profile",
    "description_max_chars",
    "description_output_tokens",
    "extraction_operation_key",
    "extraction_request_budget",
    "pin_rollup_model",
    "pinned_configuration",
]

_EXPORT_MODULES = {
    "DESCRIPTION_CONTRACT_VERSION": "harborrag_adapters.topology.descriptions",
    "DESCRIPTION_MAX_REPAIR_ATTEMPTS": "harborrag_adapters.topology.descriptions",
    "DESCRIPTION_PROMPT": "harborrag_adapters.topology.descriptions",
    "DescriptionRun": "harborrag_adapters.topology.descriptions",
    "ExtractionArtifacts": "harborrag_adapters.topology.artifacts",
    "LLMDescriptionGenerator": "harborrag_adapters.topology.descriptions",
    "LLMEntityExtractor": "harborrag_adapters.topology.extractor",
    "MAX_PROVIDER_CALLS": "harborrag_adapters.topology.extraction_budget",
    "default_extraction_profile": "harborrag_adapters.topology.extractor",
    "description_max_chars": "harborrag_adapters.topology.descriptions",
    "description_output_tokens": "harborrag_adapters.topology.descriptions",
    "extraction_operation_key": "harborrag_adapters.topology.extraction_budget",
    "extraction_request_budget": "harborrag_adapters.topology.extractor",
    "pin_rollup_model": "harborrag_adapters.topology.descriptions",
    "pinned_configuration": "harborrag_adapters.topology.extractor",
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
