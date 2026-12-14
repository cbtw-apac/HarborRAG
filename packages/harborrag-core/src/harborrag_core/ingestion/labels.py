"""Labels that tie every stored document and chunk to one tenant, project and source.

The keys are never user-filterable and never enter artifacts, fingerprints or point IDs.
"""

from __future__ import annotations

from dataclasses import dataclass

LABEL_TENANT_KEY = "harbor_tenant_id"
LABEL_PROJECT_KEY = "harbor_project_id"
LABEL_SOURCE_KEY = "harbor_source_id"
LABEL_PAYLOAD_KEYS = (LABEL_TENANT_KEY, LABEL_PROJECT_KEY, LABEL_SOURCE_KEY)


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
