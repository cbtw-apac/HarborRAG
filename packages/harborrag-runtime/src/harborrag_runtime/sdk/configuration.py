"""SDK configuration loading, kept separate from runtime orchestration.

A file is refused on any key it does not know, so a misspelled or removed setting never
vanishes without a word.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from ..config.settings import RuntimeSettings, reject_removed_access_values
from ..contracts import ExecutionMode


class HarborRAGConfig(BaseModel):
    """Typed SDK construction contract, whose environment loading stays in runtime.

    A refusal never shows its input, because the ``runtime`` mapping holds secrets such as
    the control-database URL.
    """

    model_config = ConfigDict(
        extra="forbid", arbitrary_types_allowed=True, hide_input_in_errors=True
    )

    execution_mode: ExecutionMode = ExecutionMode.DIRECT
    runtime: RuntimeSettings = Field(default_factory=RuntimeSettings)
    discover_plugins: bool = False

    @classmethod
    def from_file(cls, path: str | Path) -> HarborRAGConfig:
        """Load the SDK configuration from a YAML file.

        A removed access setting under ``runtime:`` is refused with the message its
        environment variable gets. Any other unknown key is refused by name.

        Args:
            path: The YAML file, with optional ``execution_mode``, ``discover_plugins`` and
                ``runtime`` keys.

        Returns:
            The configuration, with runtime settings built from the ``runtime:`` mapping.

        Raises:
            ValueError: The file is not a mapping, or holds a removed or unknown key.
        """
        source = Path(path)
        values = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
        if not isinstance(values, dict):
            raise ValueError("HarborRAG configuration root must be a mapping")
        unknown = set(values) - {"execution_mode", "discover_plugins", "runtime"}
        if unknown:
            names = ", ".join(sorted(str(name) for name in unknown))
            raise ValueError(f"Unknown HarborRAG configuration fields: {names}")
        runtime = values.get("runtime", {})
        if not isinstance(runtime, dict):
            raise ValueError("HarborRAG runtime configuration must be a mapping")
        reject_removed_access_values(runtime)
        unknown_runtime = set(runtime) - set(RuntimeSettings.model_fields)
        if unknown_runtime:
            names = ", ".join(sorted(str(name) for name in unknown_runtime))
            raise ValueError(f"Unknown HarborRAG runtime configuration fields: {names}")
        return cls(
            execution_mode=values.get("execution_mode", ExecutionMode.DIRECT),
            discover_plugins=values.get("discover_plugins", False),
            runtime=RuntimeSettings(**runtime),
        )
