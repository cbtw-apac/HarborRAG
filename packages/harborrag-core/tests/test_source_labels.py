"""Source labels stamped on every stored document and chunk."""

from __future__ import annotations

import pytest

from harborrag_core.ingestion.labels import LABEL_PAYLOAD_KEYS, SourceLabels

pytestmark = [pytest.mark.unit, pytest.mark.acl]


def test_source_labels_payload_uses_harbor_keys() -> None:
    """The label payload uses the harbor-prefixed keys, in the declared key order."""
    labels = SourceLabels(
        tenant_id="CANARY-TENANT-A", project_id="prj_a", source_id="src_employees"
    )

    assert labels.payload() == {
        "harbor_tenant_id": "CANARY-TENANT-A",
        "harbor_project_id": "prj_a",
        "harbor_source_id": "src_employees",
    }
    assert tuple(labels.payload()) == LABEL_PAYLOAD_KEYS


@pytest.mark.parametrize("blank_field", ["tenant_id", "project_id", "source_id"])
def test_source_labels_reject_blank_value(blank_field: str) -> None:
    """A blank tenant, project or source label is rejected, naming the field."""
    values = {"tenant_id": "T", "project_id": "P", "source_id": "S", blank_field: "  "}

    with pytest.raises(ValueError, match=blank_field):
        SourceLabels(**values)
