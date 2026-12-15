"""Temporal payloads carry access labels without breaking runs started before them."""

from __future__ import annotations

from dataclasses import replace

import pytest
from temporalio.converter import DataConverter

from harborrag_core.ingestion.labels import SourceLabels
from harborrag_runtime.temporal.schemas import SourceIngestionInput
from runtime_ingestion.pre_labels_support import recorded_source_input

pytestmark = [pytest.mark.unit, pytest.mark.acl]


@pytest.mark.asyncio
async def test_source_input_round_trips_labels_through_the_temporal_converter() -> None:
    """Labels survive the default Temporal converter and compare equal after decoding.

    Mutant killed: ``labels`` dropped or reshaped by the payload, so a worker
    would resolve different labels than the run was submitted with.
    """
    labels = SourceLabels(tenant_id="tenant-1", project_id="prj_alpha", source_id="src_alpha")
    sent = replace(recorded_source_input(), labels=labels)

    payloads = await DataConverter.default.encode([sent])
    (received,) = await DataConverter.default.decode(payloads, [SourceIngestionInput])

    assert received == sent
    assert received.labels == labels


def test_source_input_payload_without_labels_decodes_to_none() -> None:
    """A start input recorded before labels existed decodes with ``labels`` set to ``None``.

    Mutant killed: ``labels`` declared without a default, which would fail the
    decoding of every run already in flight at the upgrade.
    """
    received = recorded_source_input()

    assert received.labels is None
    assert received.task_id == "task-1"
