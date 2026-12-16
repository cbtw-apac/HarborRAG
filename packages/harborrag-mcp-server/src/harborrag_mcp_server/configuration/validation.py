"""Schema validation for MCP tool configuration overrides.

A configured default never stands in for an argument the access check reads: the
access check sees only the caller's own arguments, so such a default would be advertised
and then silently dropped.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from jsonschema.exceptions import ValidationError
from jsonschema.validators import validator_for

from harborrag_core.contracts.tools import ToolSpec
from harborrag_engine.tools.access_arguments import NARROWING_PROPERTIES, NARROWING_TOOLS

from .models import McpConfiguration, ToolConfiguration

logger = logging.getLogger("harborrag.mcp.configuration")

RETIRED_DEFAULTS: Mapping[str, Mapping[str, tuple[object, ...]]] = {
    "vector_search": {"observe_graph": (), "mode": ("flat",)}
}
"""By tool and field, the default values this release still takes of a field it closed.

Graph search is closed, so ``vector_search`` has no ``observe_graph`` and one ``mode``.
"""


def validate_tools(
    configuration: McpConfiguration,
    specs: Mapping[str, ToolSpec],
) -> None:
    """Refuse a configuration that names an unknown tool or overrides one unsafely.

    Each global override is checked on its own, and each tenant override merged over
    the global one.

    Args:
        configuration: The configuration to check.
        specs: The tools the configuration may name, by name.

    Raises:
        ValueError: A tool is unknown, or an override names an unknown field, defaults a
            required, tenant or narrowing field, breaks a field's schema, or sets a limit
            the field does not support.
    """
    configured_names = set(configuration.tools)
    for tenant in configuration.tenants.values():
        configured_names.update(tenant.tools)
    unknown = configured_names - set(specs)
    if unknown:
        raise ValueError(f"Unknown MCP tools: {', '.join(sorted(unknown))}")
    for tool_name, override in configuration.tools.items():
        _validate_tool_override(tool_name, override, specs[tool_name])
    for tenant_id, tenant in configuration.tenants.items():
        for tool_name, override in tenant.tools.items():
            global_override = configuration.tools.get(tool_name, ToolConfiguration())
            merged = ToolConfiguration(
                enabled=(
                    override.enabled if override.enabled is not None else global_override.enabled
                ),
                defaults={**global_override.defaults, **override.defaults},
                limits={**global_override.limits, **override.limits},
            )
            _validate_tool_override(
                tool_name,
                merged,
                specs[tool_name],
            )
            if "tenant_id" in override.defaults:
                raise ValueError(
                    f"Tenant {tenant_id!r} must not configure a tenant_id tool default"
                )


def _validate_tool_override(
    tool_name: str,
    override: ToolConfiguration,
    spec: ToolSpec,
) -> None:
    properties = spec.input_schema.get("properties", {})
    if not isinstance(properties, dict):
        properties = {}
    unknown = (set(override.defaults) | set(override.limits)) - set(properties)
    if unknown:
        raise ValueError(f"Unknown fields for MCP tool {tool_name}: {', '.join(sorted(unknown))}")
    required = set(spec.input_schema.get("required", []))
    protected_defaults = set(override.defaults) & (
        required | {"tenant_id"} | _narrowing_fields(spec)
    )
    if protected_defaults:
        raise ValueError(
            f"MCP tool {tool_name} must not default required, tenant or narrowing fields: "
            f"{', '.join(sorted(protected_defaults))}"
        )
    for field_name in override.defaults:
        _validate_property(tool_name, field_name, override.defaults, properties[field_name])
    for field_name, limit in override.limits.items():
        _validate_limit(
            tool_name,
            field_name,
            limit,
            properties[field_name],
            override.defaults,
        )


def _narrowing_fields(spec: ToolSpec) -> frozenset[str]:
    """Return the fields that narrow the access check of ``spec``'s tool.

    Only a tool in ``NARROWING_TOOLS`` has them. Another tool may take a field of the same
    name that means something else, such as the source scope IDs of ``list_sources``, and
    a default for that field still applies.
    """
    return frozenset(NARROWING_PROPERTIES) if spec.name in NARROWING_TOOLS else frozenset()


def _validate_limit(
    tool_name: str,
    field_name: str,
    limit: int | float,
    schema: object,
    defaults: Mapping[str, Any],
) -> None:
    field_schema = schema if isinstance(schema, dict) else {}
    field_type = field_schema.get("type")
    if field_type not in {"integer", "number"}:
        raise ValueError(f"MCP tool {tool_name}.{field_name} does not support a numeric limit")
    built_in_maximum = field_schema.get("maximum")
    if built_in_maximum is not None and limit > built_in_maximum:
        raise ValueError(f"MCP tool {tool_name}.{field_name} limit exceeds its safety maximum")
    minimum = field_schema.get("minimum")
    if minimum is not None and limit < minimum:
        raise ValueError(f"MCP tool {tool_name}.{field_name} limit is below its minimum")
    if field_type == "integer" and not isinstance(limit, int):
        raise ValueError(f"MCP tool {tool_name}.{field_name} limit must be an integer")
    default = defaults.get(field_name, field_schema.get("default"))
    if isinstance(default, (int, float)) and default > limit:
        raise ValueError(f"MCP tool {tool_name}.{field_name} default exceeds its configured limit")


def _validate_property(
    tool_name: str,
    field_name: str,
    defaults: Mapping[str, Any],
    schema: object,
) -> None:
    if not isinstance(schema, dict):
        raise ValueError(f"MCP tool {tool_name}.{field_name} has no configurable schema")
    try:
        validator = validator_for(schema)
        validator.check_schema(schema)
        validator(schema).validate(defaults[field_name])
    except ValidationError as exc:
        raise ValueError(f"Invalid default for MCP tool {tool_name}.{field_name}") from exc


def fit_to_release(
    configuration: McpConfiguration,
    specs: Mapping[str, ToolSpec],
) -> McpConfiguration:
    """Fit a file written for an earlier release to this one's tools.

    Applied to a file read from disk only. Settings this release closed, as
    ``RETIRED_DEFAULTS`` lists them, are dropped, and numeric defaults and limits above a
    tool's safety maximum are lowered. A tool's built-in ``maximum`` can
    tighten between releases (alpha2 capped graph ``max_depth`` at 4 and
    ``max_paths`` at 5), and a file written for the older ceiling must not stop
    the server starting. Each change is logged as a WARNING so the operator can
    update the file; the configuration editor still rejects them.
    """
    raw = configuration.model_dump(mode="python")
    scopes = [("", raw["tools"])] + [
        (f"tenant {tenant_id!r} ", tenant["tools"]) for tenant_id, tenant in raw["tenants"].items()
    ]
    changed = False
    for scope, tools in scopes:
        for tool_name, override in tools.items():
            spec = specs.get(tool_name)
            properties = spec.input_schema.get("properties") if spec is not None else None
            if isinstance(properties, dict):
                changed |= _drop_retired(f"{scope}{tool_name}", tool_name, override["defaults"])
                for section in ("defaults", "limits"):
                    label = f"{scope}{tool_name}"
                    changed |= _clamp_section(label, section, override[section], properties)
    return McpConfiguration.model_validate(raw) if changed else configuration


def _drop_retired(label: str, tool_name: str, defaults: dict[str, Any]) -> bool:
    """Drop the defaults of ``tool_name`` that this release no longer takes."""
    changed = False
    for field_name, still_valid in RETIRED_DEFAULTS.get(tool_name, {}).items():
        if field_name in defaults and defaults[field_name] not in still_valid:
            del defaults[field_name]
            changed = True
            logger.warning(
                "MCP configuration %s.%s default is no longer supported and is ignored. "
                "Remove it from the configuration file.",
                label,
                field_name,
            )
    return changed


def _clamp_section(
    label: str,
    section: str,
    values: dict[str, Any],
    properties: Mapping[str, object],
) -> bool:
    changed = False
    for field_name, value in values.items():
        field_schema = properties.get(field_name)
        maximum = field_schema.get("maximum") if isinstance(field_schema, dict) else None
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not isinstance(maximum, (int, float))
            or value <= maximum
        ):
            continue
        logger.warning(
            "MCP configuration %s.%s %s %s exceeds its safety maximum %s; using %s. "
            "Lower it in the configuration file.",
            label,
            field_name,
            section.removesuffix("s"),
            value,
            maximum,
            maximum,
        )
        values[field_name] = maximum
        changed = True
    return changed
