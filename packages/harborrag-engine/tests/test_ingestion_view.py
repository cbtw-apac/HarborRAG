"""``ingestion_view`` fills the spec's ``Ingestion`` object from a task, progress and links."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from harborrag_core.ingestion import IngestionTask, IngestionTaskState
from harborrag_engine.control_plane.connection_views import (
    IngestionLinks,
    IngestionViewOptions,
    ingestion_view,
)

pytestmark = pytest.mark.unit


def _task(
    request: dict[str, object] | None = None, summary: dict[str, object] | None = None
) -> IngestionTask:
    return IngestionTask(
        task_id="run-1",
        source_scope_id="scope",
        status=IngestionTaskState.RUNNING,
        request={"tenant_id": "acme", "connection_id": "default/jira-main"} | (request or {}),
        summary=summary or {},
        submitted_at=datetime(2026, 11, 6, tzinfo=UTC),
    )


def _view(
    task: IngestionTask, options: IngestionViewOptions = IngestionViewOptions()
) -> dict[str, Any]:
    return ingestion_view(task, connection=None, options=options)


def test_counters_count_published_only() -> None:
    """Only published results count as processed; unchanged ones count as skipped."""
    view = _view(
        _task(summary={"discovered": 10}),
        IngestionViewOptions(progress={"published": 5, "unchanged": 3, "failed": 2}),
    )

    assert view["counters"] == {"discovered": 10, "processed": 5, "skipped": 3, "failed": 2}


def test_stages_count_finished_documents_and_leave_out_skipped_ones() -> None:
    """Each stage counts the documents past it and those that failed in it."""
    view = _view(
        _task(summary={"discovered": 10}),
        IngestionViewOptions(
            progress={"published": 5, "unchanged": 3, "failed": 2},
            failure_stages={"ChunkAndValidate": 1, "WriteVectorProjection": 1},
        ),
    )

    assert view["stages"] == [
        {"stage": "capture", "done": 7, "failed": 0, "total": 7},
        {"stage": "interpret", "done": 6, "failed": 1, "total": 7},
        {"stage": "commit", "done": 7, "failed": 0, "total": 7},
        {"stage": "derive", "done": 5, "failed": 1, "total": 7},
        {"stage": "publish", "done": 5, "failed": 0, "total": 7},
    ]


def test_stages_without_results_are_all_zero_against_the_discovered_total() -> None:
    """A run with no results yet lists every stage at zero of the discovered total."""
    view = _view(_task(summary={"discovered": 4}))

    assert [entry["stage"] for entry in view["stages"]] == [
        "capture",
        "interpret",
        "commit",
        "derive",
        "publish",
    ]
    assert {(e["done"], e["failed"], e["total"]) for e in view["stages"]} == {(0, 0, 4)}


def test_links_use_configured_bases() -> None:
    """Links point at the configured Temporal and Grafana bases, and are empty without them."""
    links = IngestionLinks(
        temporal_ui_url="http://t:8233", temporal_namespace="harborrag", grafana_url="http://g:3000"
    )

    view = _view(_task(), IngestionViewOptions(links=links))

    assert "harborrag-source:run-1" in view["links"]["temporal"]
    assert "run-1" in view["links"]["grafana"]
    assert view["links"]["langfuse"] == ""
    assert _view(_task())["links"] == {"temporal": "", "grafana": "", "langfuse": ""}
    unset = IngestionLinks(temporal_ui_url=None, temporal_namespace="harborrag", grafana_url=None)
    assert _view(_task(), IngestionViewOptions(links=unset))["links"] == {
        "temporal": "",
        "grafana": "",
        "langfuse": "",
    }


def test_links_drop_a_trailing_slash_of_the_bases() -> None:
    """A base URL ending in a slash gives a link without a double slash."""
    links = IngestionLinks(
        temporal_ui_url="http://x:8080/",
        temporal_namespace="harborrag",
        grafana_url="http://g:3000/",
    )

    view = _view(_task(), IngestionViewOptions(links=links))

    assert view["links"]["temporal"] == (
        "http://x:8080/namespaces/harborrag/workflows/harborrag-source:run-1"
    )
    assert view["links"]["grafana"] == "http://g:3000/d/harborrag-ingestion?var-run=run-1"


def test_retry_run_workflow_id() -> None:
    """A retry run has the retry workflow ID and discovers the documents it retries."""
    view = _view(_task({"retry_of": "run-0", "document_ids": ["a", "b", "c"]}))

    assert view["workflow_id"] == "harborrag-retry:run-1"
    assert view["counters"]["discovered"] == 3


def test_principal_type_from_request() -> None:
    """The principal comes from the request, and is a user when the request names none."""
    view = _view(_task({"actor_type": "api_key", "actor": "key-1"}))

    assert view["triggered_by"] == {"principal_type": "api_key", "principal_id": "key-1"}
    assert _view(_task())["triggered_by"]["principal_type"] == "user"


def test_principal_and_mode_the_caller_knows_win_over_the_request() -> None:
    """A principal and a mode the caller passes replace what the request records."""
    task = _task({"actor_type": "api_key", "actor": "key-1", "force_reprocess": True})

    view = _view(
        task,
        IngestionViewOptions(triggered_by="u_alex", principal_type="user", mode="incremental"),
    )

    assert view["triggered_by"] == {"principal_type": "user", "principal_id": "u_alex"}
    assert view["mode"] == "incremental"
    assert _view(task)["mode"] == "force"


def test_run_of_deleted_connection_falls_back_to_source_key() -> None:
    """Without its connection, a run takes its IDs from the stored source key."""
    view = _view(_task())
    bare = _view(_task({"connection_id": "jira-main"}))

    assert (view["tenant_id"], view["project_id"], view["connection_id"]) == (
        "acme",
        "default",
        "jira-main",
    )
    assert (bare["project_id"], bare["connection_id"]) == ("", "jira-main")


def test_discovered_never_below_counted_results() -> None:
    """The discovered count is never below the results already counted."""
    view = _view(_task(), IngestionViewOptions(progress={"published": 2, "failed": 1}))

    assert view["counters"] == {"discovered": 3, "processed": 2, "skipped": 0, "failed": 1}


def test_settings_revision_prefers_settings_revision() -> None:
    """The settings revision wins over the configuration fingerprint, and both may be absent."""
    both = _task({"settings_revision": "rev_7", "configuration_fingerprint": "abc"})

    assert _view(both)["settings_revision"] == "rev_7"
    assert _view(_task({"configuration_fingerprint": "abc"}))["settings_revision"] == "abc"
    assert _view(_task())["settings_revision"] == ""


def test_connection_revision_is_the_stored_fingerprint_or_none() -> None:
    """A run shows the connection fingerprint it stored, and ``None`` when it stored none.

    A retry run stores none, because each document it retries keeps the connection version
    of the original run.

    Mutant killed: an empty string or the settings revision shown for a run without one.
    """
    pinned = _task({"settings_revision": "rev_7", "configuration_fingerprint": "connection-abc"})
    retry = _task({"retry_of": "run-0", "document_ids": ["a"], "settings_revision": "rev_7"})

    assert _view(pinned)["connection_revision"] == "connection-abc"
    assert _view(retry)["connection_revision"] is None
    assert _view(_task({"configuration_fingerprint": ""}))["connection_revision"] is None
