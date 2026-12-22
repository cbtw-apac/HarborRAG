"""Labels that tie every stored document and chunk to one tenant, project and source.

The keys are never user-filterable and never enter artifacts, fingerprints or point IDs.
The Temporal workflow sandbox imports this module, so it imports the standard library only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

LABEL_TENANT_KEY = "harbor_tenant_id"
LABEL_PROJECT_KEY = "harbor_project_id"
LABEL_SOURCE_KEY = "harbor_source_id"
LABEL_PAYLOAD_KEYS = (LABEL_TENANT_KEY, LABEL_PROJECT_KEY, LABEL_SOURCE_KEY)
_STORED_LABEL_FIELDS = ("tenant_id", "project_id", "source_id")


@dataclass(frozen=True, slots=True)
class SourceLabels:
    """The tenant, project and source a document belongs to.

    Attributes:
        tenant_id: Tenant that owns the document; not blank.
        project_id: ``projects.id`` of the owning project; not blank.
        source_id: ``sources.id`` of the owning source; not blank.
    """

    tenant_id: str
    project_id: str
    source_id: str

    def __post_init__(self) -> None:
        """Reject a blank tenant, project or source ID."""
        for name in ("tenant_id", "project_id", "source_id"):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} must not be blank")

    def payload(self) -> dict[str, str]:
        """Return the labels under their store payload keys."""
        return {
            LABEL_TENANT_KEY: self.tenant_id,
            LABEL_PROJECT_KEY: self.project_id,
            LABEL_SOURCE_KEY: self.source_id,
        }


def labels_to_json(labels: SourceLabels) -> dict[str, str]:
    """Return labels as the JSON object a task row or a dispatch plan stores."""
    return {name: getattr(labels, name) for name in _STORED_LABEL_FIELDS}


def labels_from_json(stored: object) -> SourceLabels:
    """Rebuild labels from the JSON object ``labels_to_json`` wrote.

    Args:
        stored: The value read back from JSON.

    Returns:
        The labels it holds.

    Raises:
        ValueError: ``stored`` is not an object holding three non-blank strings.
    """
    if not isinstance(stored, Mapping):
        raise ValueError("stored source labels are not an object")
    values = tuple(stored.get(name) for name in _STORED_LABEL_FIELDS)
    texts = tuple(value for value in values if isinstance(value, str) and value.strip())
    if len(texts) != len(_STORED_LABEL_FIELDS):
        raise ValueError("stored source labels are incomplete")
    return SourceLabels(*texts)
