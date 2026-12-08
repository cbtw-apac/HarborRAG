"""The internal-to-spec failure stage table."""

from __future__ import annotations

import pytest

from harborrag_core.ingestion.stages import (
    SPEC_STAGE_ORDER,
    SPEC_STAGES,
    internal_stages,
    spec_stage,
    stage_progress,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("internal", "expected"),
    [
        ("FetchAndCaptureRaw", "capture"),
        ("ParseAndNormalize", "interpret"),
        ("ChunkAndValidate", "interpret"),
        ("PersistCanonical", "commit"),
        ("SyncContentUnits", "commit"),
        ("EncodeChunks", "derive"),
        ("BuildProjections", "derive"),
        ("WriteVectorProjection", "derive"),
        ("WriteGraphProjection", "derive"),
        ("BuildRelations", "derive"),
        ("VerifyProjections", "publish"),
        ("PublishVersion", "publish"),
        ("Unheard", "capture"),
        (None, "capture"),
    ],
)
def test_spec_stage_maps_each_internal_stage(internal: str | None, expected: str) -> None:
    assert spec_stage(internal) == expected


def test_internal_stages_inverts_the_table() -> None:
    assert internal_stages("interpret") == {"ParseAndNormalize", "ChunkAndValidate"}
    assert internal_stages("publish") == {"VerifyProjections", "PublishVersion"}
    assert internal_stages("nope") == frozenset()
    covered = set().union(*(internal_stages(s) for s in set(SPEC_STAGES.values())))
    assert covered == set(SPEC_STAGES)


def _by_stage(entries: list[dict[str, object]]) -> dict[object, tuple[object, object, object]]:
    return {entry["stage"]: (entry["done"], entry["failed"], entry["total"]) for entry in entries}


def test_stage_progress_lists_the_five_spec_stages_in_order() -> None:
    entries = stage_progress(total=0, published=0, failures={})

    assert [entry["stage"] for entry in entries] == list(SPEC_STAGE_ORDER)
    assert SPEC_STAGE_ORDER == ("capture", "interpret", "commit", "derive", "publish")
    assert all((e["done"], e["failed"], e["total"]) == (0, 0, 0) for e in entries)


def test_stage_progress_counts_published_documents_done_everywhere() -> None:
    entries = _by_stage(stage_progress(total=5, published=3, failures={}))

    assert set(entries.values()) == {(3, 0, 5)}


def test_a_chunking_failure_has_already_committed() -> None:
    """``ChunkAndValidate`` is ``interpret`` but runs after both ``commit`` steps."""
    entries = _by_stage(stage_progress(total=1, published=0, failures={"ChunkAndValidate": 1}))

    assert entries == {
        "capture": (1, 0, 1),
        "interpret": (0, 1, 1),
        "commit": (1, 0, 1),
        "derive": (0, 0, 1),
        "publish": (0, 0, 1),
    }


@pytest.mark.parametrize(
    ("internal", "failed_stage", "done_stages"),
    [
        ("FetchAndCaptureRaw", "capture", set()),
        ("ParseAndNormalize", "interpret", {"capture"}),
        ("SyncContentUnits", "commit", {"capture"}),
        ("PersistCanonical", "commit", {"capture"}),
        ("EncodeChunks", "derive", {"capture", "interpret", "commit"}),
        ("WriteGraphProjection", "derive", {"capture", "interpret", "commit"}),
        ("VerifyProjections", "publish", {"capture", "interpret", "commit", "derive"}),
        ("PublishVersion", "publish", {"capture", "interpret", "commit", "derive"}),
        ("Unheard", "capture", set()),
        ("", "capture", set()),
    ],
)
def test_a_failure_counts_done_for_the_stages_it_passed(
    internal: str, failed_stage: str, done_stages: set[str]
) -> None:
    entries = _by_stage(stage_progress(total=1, published=0, failures={internal: 1}))

    assert {stage for stage, (done, _, _) in entries.items() if done} == done_stages
    assert {stage for stage, (_, failed, _) in entries.items() if failed} == {failed_stage}


def test_stage_progress_sums_mixed_outcomes() -> None:
    entries = _by_stage(
        stage_progress(
            total=10,
            published=4,
            failures={"FetchAndCaptureRaw": 1, "EncodeChunks": 2, "PublishVersion": 1},
        )
    )

    assert entries == {
        "capture": (7, 1, 10),
        "interpret": (7, 0, 10),
        "commit": (7, 0, 10),
        "derive": (5, 2, 10),
        "publish": (4, 1, 10),
    }
