"""The MCP configuration store: defaults, limits, overrides, revisions and safe writes."""

from __future__ import annotations

import errno
import logging
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Event

import pytest
from acl_support import reader_callers, tenant_reader

import harborrag_mcp_server.configuration.store as store_module
from harborrag_engine.tools.base import BaseTool, ToolSpec
from harborrag_engine.tools.vector_search import VectorSearchTool
from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.configuration import (
    ConfigurationReadOnlyError,
    ConfigurationRevisionError,
    McpConfiguration,
    McpConfigurationStore,
)
from harborrag_mcp_server.server.server import McpServer


@dataclass(slots=True)
class ConfigurableTool(BaseTool):
    """A search tool whose ``top_k`` and filters the configuration can default and limit.

    Attributes:
        spec: The tool's name and schemas.
    """

    spec = ToolSpec(
        "search",
        "Configurable search.",
        {
            "type": "object",
            "required": ["query", "tenant_id"],
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "tenant_id": {"type": "string", "minLength": 1},
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "default": 5,
                },
                "filters": {
                    "type": "object",
                    "properties": {
                        "tags": {"type": "array", "items": {"type": "string"}},
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
        output_schema={"type": "object"},
    )

    async def call(self, arguments, *, principal_id):
        """Echo the arguments the tool ran with, after configured defaults."""
        return {"results": [], "arguments": arguments, "principal_id": principal_id}


def _store(tmp_path, configuration, *, environment=None, path=None):
    """Build a store over ``configuration`` for the configurable search tool."""
    audit = McpAuditLog(path=tmp_path / "audit.jsonl")
    return McpConfigurationStore(
        path=path or tmp_path / "mcp.yaml",
        configuration=McpConfiguration.model_validate(configuration),
        specs=[ConfigurableTool.spec],
        audit=audit,
        environment=environment or {},
    )


@pytest.mark.asyncio
async def test_global_and_tenant_defaults_apply_at_call_time(tmp_path) -> None:
    """Each call gets its resolved tenant's defaults, limits and enablement."""
    store = _store(
        tmp_path,
        {
            "tools": {"search": {"defaults": {"top_k": 5}, "limits": {"top_k": 10}}},
            "tenants": {
                "priority": {"tools": {"search": {"defaults": {"top_k": 2}}}},
                "blocked": {"tools": {"search": {"enabled": False}}},
            },
        },
    )
    reader = tenant_reader("standard", "priority", "blocked")
    server = McpServer(
        tools=[ConfigurableTool()],
        audit=store.audit,
        configuration=store,
        access=reader.service,
    )
    caller = await reader_callers(reader)()

    standard = await server.call_tool(
        "search", {"query": "q", "tenant_id": "standard"}, caller=caller
    )
    priority = await server.call_tool(
        "search", {"query": "q", "tenant_id": "priority"}, caller=caller
    )

    assert standard["arguments"]["top_k"] == 5
    assert priority["arguments"]["top_k"] == 2
    with pytest.raises(ValueError, match="tool schema"):
        await server.call_tool(
            "search",
            {"query": "q", "tenant_id": "standard", "top_k": 11},
            caller=caller,
        )
    with pytest.raises(PermissionError, match="disabled"):
        await server.call_tool("search", {"query": "q", "tenant_id": "blocked"}, caller=caller)
    with pytest.raises(ValueError, match="must not hold whitespace"):
        await server.call_tool("search", {"query": "q", "tenant_id": " blocked "}, caller=caller)


def test_configuration_rejects_unsafe_or_unknown_values(tmp_path) -> None:
    """Unknown tools, required defaults, over-maximum limits and padded tenants are refused."""
    with pytest.raises(ValueError, match="Unknown MCP tools"):
        _store(tmp_path, {"tools": {"missing": {"enabled": True}}})
    with pytest.raises(ValueError, match="must not default required"):
        _store(tmp_path, {"tools": {"search": {"defaults": {"tenant_id": "unsafe"}}}})
    with pytest.raises(ValueError, match="safety maximum"):
        _store(tmp_path, {"tools": {"search": {"limits": {"top_k": 21}}}})
    with pytest.raises(ValueError, match="Invalid default"):
        _store(tmp_path, {"tools": {"search": {"defaults": {"top_k": "many"}}}})
    with pytest.raises(ValueError, match="surrounding whitespace"):
        _store(tmp_path, {"tenants": {" demo ": {}}})


def test_environment_overrides_are_effective_but_not_persisted(tmp_path) -> None:
    """Environment overrides change the effective view, not the saved configuration."""
    store = _store(
        tmp_path,
        {"tools": {"search": {"enabled": True}}},
        environment={
            "HARBORRAG_MCP_DISABLED_TOOLS": "search",
            "HARBORRAG_MCP_MAX_RESULTS": "7",
        },
    )

    description = store.describe()

    assert store.enabled_tool_names() == []
    assert store.policy().max_results == 7
    assert description["configuration"]["tools"]["search"]["enabled"] is True
    assert description["effective"]["tools"]["search"]["enabled"] is False
    assert description["environment_overrides"] == [
        "HARBORRAG_MCP_DISABLED_TOOLS",
        "HARBORRAG_MCP_MAX_RESULTS",
    ]


def test_effective_configuration_does_not_expose_cached_nested_values(tmp_path) -> None:
    """Mutating a returned view leaves the store's cached configuration unchanged."""
    store = _store(
        tmp_path,
        {"tools": {"search": {"defaults": {"filters": {"tags": ["original"]}}}}},
    )

    exposed = store.effective()
    exposed.tools["search"].defaults["filters"]["tags"].append("mutated")

    assert store.effective().tools["search"].defaults["filters"] == {"tags": ["original"]}
    assert store.resolve("search", None).defaults["filters"] == {"tags": ["original"]}


def test_atomic_replace_revision_reload_and_audit(tmp_path) -> None:
    """A replace writes privately, audits, checks the revision, and a reload reads it back."""
    store = _store(tmp_path, {"tools": {"search": {"enabled": True}}})
    initial = store.describe()
    replacement = McpConfiguration.model_validate({"tools": {"search": {"enabled": False}}})

    saved = store.replace(
        replacement,
        principal_id="owner-1",
        expected_revision=initial["revision"],
    )

    assert saved["restart_required"] is True
    assert store.path.stat().st_mode & 0o777 == 0o600
    assert store.audit.entries[-1]["event"] == "configuration_changed"
    assert "configuration" not in store.audit.entries[-1]
    with pytest.raises(ConfigurationRevisionError):
        store.replace(
            replacement,
            principal_id="owner-1",
            expected_revision=initial["revision"],
        )
    reloaded = store.reload(principal_id="owner-2")
    assert reloaded["configuration"]["tools"]["search"]["enabled"] is False


def test_reload_holds_the_update_lock_while_reading(tmp_path, monkeypatch) -> None:
    """A replace waits for a reload that is still reading, then wins.

    Each thread runs as a future, so an error in either is raised again here.
    """
    import harborrag_mcp_server.configuration.store as store_module

    store = _store(tmp_path, {"tools": {"search": {"enabled": True}}})
    store.replace(
        McpConfiguration.model_validate({"tools": {"search": {"enabled": True}}}),
        principal_id="setup",
    )
    original_read = store_module._read_configuration
    read_started = Event()
    release_read = Event()
    replace_started = Event()
    replace_completed = Event()

    def blocked_read(path):
        """Hold the reload's read until the test releases it."""
        read_started.set()
        assert release_read.wait(timeout=2)
        return original_read(path)

    monkeypatch.setattr(store_module, "_read_configuration", blocked_read)
    replacement = McpConfiguration.model_validate({"tools": {"search": {"enabled": False}}})

    def replace() -> None:
        """Replace the configuration, marking when it starts and completes."""
        replace_started.set()
        store.replace(replacement, principal_id="replacer")
        replace_completed.set()

    with ThreadPoolExecutor(max_workers=2) as threads:
        reloading = threads.submit(store.reload, principal_id="reloader")
        assert read_started.wait(timeout=2)
        replacing = threads.submit(replace)
        assert replace_started.wait(timeout=2)
        assert not replace_completed.wait(timeout=0.1)
        release_read.set()
        reloading.result(timeout=2)
        replacing.result(timeout=2)

    assert replace_completed.is_set()
    assert store.snapshot().tools["search"].enabled is False


def test_loaded_file_above_a_safety_maximum_is_clamped_with_a_warning(tmp_path, caplog) -> None:
    """A file over a safety maximum loads clamped, and the editor still refuses to write it.

    ``reload()`` reads the same file, so it accepts what startup accepted.
    """
    config_path = tmp_path / "mcp.yaml"
    config_path.write_text(
        "version: 1\ntools:\n  search:\n    defaults: {top_k: 25}\n    limits: {top_k: 30}\n"
        "tenants:\n  acme:\n    tools:\n      search:\n        limits: {top_k: 40}\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="harborrag.mcp.configuration"):
        store = McpConfigurationStore.load(
            path=config_path,
            specs=[ConfigurableTool.spec],
            audit=McpAuditLog(path=tmp_path / "audit.jsonl"),
            environment={},
        )

    assert store.resolve("search", None).defaults["top_k"] == 20
    assert store.resolve("search", None).limits == {"top_k": 20}
    assert store.resolve("search", "acme").limits == {"top_k": 20}
    warnings = [record.getMessage() for record in caplog.records]
    assert any("search.top_k default 25 exceeds its safety maximum 20" in m for m in warnings)
    assert any("'acme' search.top_k limit 40" in m for m in warnings)

    assert store.reload(principal_id="owner")["effective"]["tools"]["search"]["limits"] == {
        "top_k": 20
    }
    with pytest.raises(ValueError, match="safety maximum"):
        store.replace(
            McpConfiguration.model_validate({"tools": {"search": {"limits": {"top_k": 21}}}}),
            principal_id="owner",
        )


def test_a_file_with_closed_graph_defaults_still_loads_with_a_warning(tmp_path, caplog) -> None:
    """Defaults of the closed graph options are dropped from the file, globally and per tenant.

    Mutants killed: the server refusing to start after the upgrade over a default the
    earlier release accepted; and a default this release still takes dropped with them.
    """
    config_path = tmp_path / "mcp.yaml"
    config_path.write_text(
        "version: 1\ntools:\n  vector_search:\n"
        "    defaults: {top_k: 7, mode: local_semantic, observe_graph: false}\n"
        "tenants:\n  acme:\n    tools:\n      vector_search:\n"
        "        defaults: {mode: flat, observe_graph: true}\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="harborrag.mcp.configuration"):
        store = McpConfigurationStore.load(
            path=config_path,
            specs=[VectorSearchTool.spec],
            audit=McpAuditLog(path=tmp_path / "audit.jsonl"),
            environment={},
        )

    assert store.snapshot().tools["vector_search"].defaults == {"top_k": 7}
    assert store.snapshot().tenants["acme"].tools["vector_search"].defaults == {"mode": "flat"}
    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == 3
    assert any("'acme' vector_search.observe_graph default" in warning for warning in warnings)


def test_alpha1_shipped_configuration_loads_against_the_current_catalog(tmp_path) -> None:
    """The alpha1 server configuration still loads, clamped to the current graph caps.

    It allowed graph ``max_depth`` 8 and ``max_paths`` 20; the graph tools now cap them at
    4 and 5. It is checked against the whole catalog, so it loads while the graph tools are
    closed under ACL.
    """
    config_path = tmp_path / "mcp.yaml"
    config_path.write_text(
        "version: 1\ntools:\n"
        "  graph_path_search:\n"
        "    defaults: {relationship_types: [], max_depth: 4, max_paths: 10, direction: both}\n"
        "    limits: {max_depth: 8, max_paths: 20}\n"
        "  graph_subgraph_search:\n"
        "    defaults: {relationship_types: [], max_depth: 2, max_nodes: 20, direction: both}\n"
        "    limits: {max_depth: 8, max_nodes: 20}\n",
        encoding="utf-8",
    )
    registry = McpServer(audit=McpAuditLog(path=tmp_path / "audit.jsonl"))

    store = McpConfigurationStore.load(
        path=config_path, specs=registry.catalog_specs(), audit=registry.audit, environment={}
    )

    path = store.resolve("graph_path_search", None)
    assert path.defaults["max_paths"] == 5
    assert path.limits == {"max_depth": 4, "max_paths": 5}
    assert store.resolve("graph_subgraph_search", None).limits["max_depth"] == 4


@pytest.fixture
def read_only_directory(tmp_path: Path) -> Iterator[Path]:
    """A directory the server cannot write into, as a read-only config mount is."""
    directory = tmp_path / "mounted"
    directory.mkdir()
    directory.chmod(0o555)
    yield directory
    directory.chmod(0o755)


_ROOT_IGNORES_PERMISSIONS = pytest.mark.skipif(
    os.geteuid() == 0, reason="root can write into a directory without write permission"
)


@pytest.mark.unit
@_ROOT_IGNORES_PERMISSIONS
def test_store_says_whether_its_file_can_be_saved(tmp_path, read_only_directory) -> None:
    """The description says whether the file can be saved where it lives."""
    saved_beside_tests = _store(tmp_path, {})
    mounted = _store(tmp_path, {}, path=read_only_directory / "mcp.yaml")
    not_created_yet = _store(tmp_path, {}, path=tmp_path / "later" / "mcp.yaml")

    assert saved_beside_tests.describe()["writable"] is True
    assert mounted.describe()["writable"] is False
    assert not_created_yet.describe()["writable"] is True


@pytest.mark.unit
@_ROOT_IGNORES_PERMISSIONS
def test_replace_on_a_read_only_directory_refuses_and_keeps_the_configuration(
    tmp_path, read_only_directory
) -> None:
    """A replace into a read-only directory is refused and changes nothing."""
    store = _store(tmp_path, {}, path=read_only_directory / "mcp.yaml")
    revision = store.describe()["revision"]
    update = McpConfiguration.model_validate({"tools": {"search": {"defaults": {"top_k": 3}}}})

    with pytest.raises(ConfigurationReadOnlyError, match="read-only"):
        store.replace(update, principal_id="owner")

    assert store.describe()["revision"] == revision
    assert list(read_only_directory.iterdir()) == []


@pytest.mark.unit
@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM, errno.EROFS])
def test_replace_reports_a_refused_write_as_read_only(
    tmp_path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """A write refused for permissions or a read-only file system reads as read-only."""
    store = _store(tmp_path, {})
    monkeypatch.setattr(store_module, "_write_configuration", _failing_write(code))

    with pytest.raises(ConfigurationReadOnlyError):
        store.replace(McpConfiguration(), principal_id="owner")


@pytest.mark.unit
def test_replace_does_not_call_a_full_disk_read_only(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk is reported as itself, not as a read-only configuration."""
    store = _store(tmp_path, {})
    monkeypatch.setattr(store_module, "_write_configuration", _failing_write(errno.ENOSPC))

    with pytest.raises(OSError, match="No space left") as failure:
        store.replace(McpConfiguration(), principal_id="owner")

    assert not isinstance(failure.value, ConfigurationReadOnlyError)


def _failing_write(code: int) -> Callable[..., None]:
    """Return a configuration writer that fails with the OS error ``code``."""

    def write(*_: object) -> None:
        raise OSError(code, os.strerror(code))

    return write
