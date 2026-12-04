"""Map the pipeline's internal stage names onto the spec's five failure stages."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

DEFAULT_SPEC_STAGE = "capture"
SPEC_STAGES: Mapping[str, str] = MappingProxyType(
    {
        "FetchAndCaptureRaw": "capture",
        "ParseAndNormalize": "interpret",
        "ChunkAndValidate": "interpret",
        "PersistCanonical": "commit",
        "SyncContentUnits": "commit",
        "EncodeChunks": "derive",
        "BuildProjections": "derive",
        "WriteVectorProjection": "derive",
        "WriteGraphProjection": "derive",
        "BuildRelations": "derive",
        "VerifyProjections": "publish",
        "PublishVersion": "publish",
    }
)

DOCUMENT_STAGE_ORDER: tuple[str, ...] = (
    "SyncContentUnits",
    "PersistCanonical",
    "ChunkAndValidate",
    "EncodeChunks",
    "BuildRelations",
    "BuildProjections",
    "WriteVectorProjection",
    "WriteGraphProjection",
    "VerifyProjections",
)


def spec_stage(internal: str | None) -> str:
    """Return the spec stage of an internal stage; unknown or missing is ``capture``."""
    return SPEC_STAGES.get(internal or "", DEFAULT_SPEC_STAGE)


def internal_stages(spec: str) -> frozenset[str]:
    """Return the internal stages a spec stage covers; empty for an unknown spec stage."""
    return frozenset(internal for internal, mapped in SPEC_STAGES.items() if mapped == spec)


SPEC_STAGE_ORDER: tuple[str, ...] = ("capture", "interpret", "commit", "derive", "publish")

# Every document runs these in this order, so a document that failed at one step
# has passed every step before it.
_PIPELINE_ORDER: tuple[str, ...] = (
    "FetchAndCaptureRaw",
    "ParseAndNormalize",
    *DOCUMENT_STAGE_ORDER,
    "PublishVersion",
)
_POSITION = {internal: index for index, internal in enumerate(_PIPELINE_ORDER)}
# A spec stage is done once its last internal step is. The spec stages overlap in
# the pipeline: ``ChunkAndValidate`` (interpret) runs after both commit steps.
_LAST_STEP = {
    spec: max(_POSITION[internal] for internal in internal_stages(spec))
    for spec in SPEC_STAGE_ORDER
}


def stage_progress(
    *, total: int, published: int, failures: Mapping[str, int]
) -> list[dict[str, str | int]]:
    """Return each spec stage's ``{stage, done, failed, total}`` from finished documents.

    Only finished documents count, so a running run lags by the documents in flight.
    A published document is done at every stage. A failed one is done at the stages
    whose last step comes before the step it failed at, and failed at the spec stage
    of that step; an unknown or missing step is a ``capture`` failure.

    Args:
        total: Documents the stages run on: discovered minus skipped.
        published: Documents that published.
        failures: Failed documents by the internal step they failed at.

    Returns:
        One entry per spec stage, in pipeline order.
    """
    done = dict.fromkeys(SPEC_STAGE_ORDER, published)
    failed = dict.fromkeys(SPEC_STAGE_ORDER, 0)
    for internal, count in failures.items():
        position = _POSITION.get(internal, 0)
        failed[spec_stage(internal)] += count
        for spec in SPEC_STAGE_ORDER:
            if _LAST_STEP[spec] < position:
                done[spec] += count
    return [
        {"stage": spec, "done": done[spec], "failed": failed[spec], "total": total}
        for spec in SPEC_STAGE_ORDER
    ]
