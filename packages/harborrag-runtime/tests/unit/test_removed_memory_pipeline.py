"""The long-term memory pipeline is gone: chat keeps its history window, erasure keeps its store."""

from __future__ import annotations

import dataclasses

import pytest

from harborrag_runtime.composition.control_plane import ControlPlaneRepositories
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory import MemoryContext
from harborrag_runtime.sdk import HarborRAG, HarborRAGConfig

pytestmark = pytest.mark.unit


def test_runtime_settings_carry_no_memory_pipeline_fields() -> None:
    assert [name for name in RuntimeSettings.model_fields if name.startswith("memory_")] == []


def test_a_leftover_memory_variable_does_not_stop_the_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HARBORRAG_MEMORY_ENABLED", "false")
    monkeypatch.setenv("HARBORRAG_MEMORY_RECALL_TOP_K", "12")

    settings = RuntimeSettings()

    assert not hasattr(settings, "memory_enabled")


def test_the_sdk_has_no_memory_facade() -> None:
    assert not hasattr(HarborRAG(HarborRAGConfig()), "memory")


def test_memory_context_holds_only_the_replayed_window_and_the_query() -> None:
    assert [field.name for field in dataclasses.fields(MemoryContext)] == [
        "messages",
        "standalone_query",
    ]


def test_the_control_plane_still_offers_the_memory_store_erasure_reads() -> None:
    assert ControlPlaneRepositories.__dataclass_fields__["memories"].default is None
