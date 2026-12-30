from __future__ import annotations

from collections.abc import MutableMapping
from dataclasses import fields, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

HUB_KERNELS_SWITCH = "USE_HUB_KERNELS"
"""Environment variable transformers reads on each model load to allow Hub kernels."""


def keep_hub_kernels_off(environment: MutableMapping[str, str]) -> None:
    """Turn Hub kernels off in an environment that doesn't set them.

    From 5.25, transformers replaces model layers with compiled kernels it downloads
    from the Hugging Face Hub. ``uv.lock`` doesn't pin that code, so it runs only when
    an operator sets ``USE_HUB_KERNELS=YES``.

    Args:
        environment: Environment of the process that loads the models, changed in place.
    """

    environment.setdefault(HUB_KERNELS_SWITCH, "NO")


def merge_dataclass_options[OptionT: "DataclassInstance"](
    options: OptionT | None,
    option_type: type[OptionT],
    overrides: dict[str, Any],
) -> OptionT:
    """Merge explicit option objects with keyword overrides for backend setup."""
    merged = options or option_type()
    if not overrides:
        return merged
    supported = {field.name for field in fields(merged)}
    unknown = sorted(set(overrides) - supported)
    if unknown:
        names = ", ".join(unknown)
        raise TypeError(f"Unsupported option(s) for {option_type.__name__}: {names}")
    return replace(merged, **overrides)
