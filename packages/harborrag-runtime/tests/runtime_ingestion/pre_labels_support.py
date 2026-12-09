"""The source run input recorded before access labels existed."""

from __future__ import annotations

import json
from pathlib import Path

from google.protobuf.json_format import ParseDict
from temporalio.api.common.v1 import Payloads
from temporalio.converter import DataConverter

from harborrag_runtime.temporal.schemas import SourceIngestionInput

_RECORDED_SOURCE = (
    Path(__file__).parent
    / "unit"
    / "temporal"
    / "histories"
    / "pre_labels"
    / "source_completed.json"
)


def recorded_source_input() -> SourceIngestionInput:
    """Decode the start input of ``source_completed.json`` as today's payload type."""
    started = json.loads(_RECORDED_SOURCE.read_text())["events"][0][
        "workflowExecutionStartedEventAttributes"
    ]
    payloads = Payloads()
    ParseDict(started["input"], payloads)
    (decoded,) = DataConverter.default.payload_converter.from_payloads(
        list(payloads.payloads), [SourceIngestionInput]
    )
    assert isinstance(decoded, SourceIngestionInput)
    return decoded
