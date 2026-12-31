"""Which project row a delete job was started for."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from harborrag_core.domain.job import Job
from harborrag_core.domain.project import Project
from harborrag_core.domain.project_removal import is_cascade, is_deleting, project_delete_job

pytestmark = pytest.mark.unit

CREATED_AT = datetime(2026, 12, 25, 9, 0, 0, 123456, tzinfo=UTC)
TICK = timedelta(microseconds=1)
PROJECT = Project(
    id="demo", tenant_id="acme", name="Demo", collection="demo", created_at=CREATED_AT
)


def _stored_job(*, cascade: bool = True) -> Job:
    """Return a delete job of ``PROJECT`` whose payload went through JSON, as in the database."""
    job = project_delete_job(PROJECT, job_id="job_demo", actor="u", cascade=cascade)
    return replace(job, payload=json.loads(json.dumps(job.payload)))


def _job_of_an_older_release() -> Job:
    """Return a delete job that does not say when its project was created."""
    return replace(_stored_job(), payload={"project": "demo", "actor": "u"}, enqueued_at=CREATED_AT)


@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        pytest.param(CREATED_AT, True, id="its_own_row"),
        pytest.param(
            CREATED_AT.astimezone(timezone(timedelta(hours=7))), True, id="same_time_elsewhere"
        ),
        pytest.param(CREATED_AT + TICK, False, id="created_again_later"),
        pytest.param(CREATED_AT - TICK, False, id="an_earlier_row"),
    ],
)
def test_a_job_is_deleting_only_the_row_it_was_started_for(
    created_at: datetime, *, expected: bool
) -> None:
    """The creation times must be the same instant, so a project created again is not hit.

    Kills the mutants: the ID compared alone; the times compared as text; and ``<=`` in
    place of an exact match.
    """
    assert is_deleting(_stored_job(), replace(PROJECT, created_at=created_at)) is expected


@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        pytest.param(CREATED_AT - TICK, True, id="older_than_the_job"),
        pytest.param(CREATED_AT, True, id="as_old_as_the_job"),
        pytest.param(CREATED_AT + TICK, False, id="created_after_the_job"),
    ],
)
def test_a_job_of_an_older_release_is_matched_by_when_it_was_queued(
    created_at: datetime, *, expected: bool
) -> None:
    """Such a job cannot be about a project created after it.

    Kills the mutants: a job without the creation time matched by ID alone, which deletes
    the project created again; and never matched, which leaves the old delete unfinished.
    """
    project = replace(PROJECT, created_at=created_at)

    assert is_deleting(_job_of_an_older_release(), project) is expected


@pytest.mark.parametrize(
    "change",
    [
        {"status": "succeeded"},
        {"status": "failed"},
        {"job_type": "delete_connection"},
        {"tenant_id": "other"},
        {"project_id": "other"},
    ],
    ids=lambda change: next(iter(change)) + "_" + next(iter(change.values())),
)
def test_another_job_is_not_deleting_the_project(change: dict[str, str]) -> None:
    """Only a running delete job of the project's own tenant and ID counts."""
    assert is_deleting(replace(_stored_job(), **change), PROJECT) is False


def test_a_job_that_does_not_say_is_a_cascade() -> None:
    """Older releases saved a job for a cascade only, so a missing mark means a cascade.

    Kills the mutant that reads a missing mark as "no cascade": recovery would then stop
    at the live connections and never finish the delete.
    """
    assert is_cascade(_stored_job(cascade=True)) is True
    assert is_cascade(_stored_job(cascade=False)) is False
    assert is_cascade(_job_of_an_older_release()) is True
