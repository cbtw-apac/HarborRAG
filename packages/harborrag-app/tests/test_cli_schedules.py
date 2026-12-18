"""``harborrag schedules``: body validation, paging, ETags, errors and confirmation."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from app_test_fixtures import MockAppService
from cli_fakes import Call, FakeOperations, serving
from cli_operation_samples import SAMPLES

from harborrag_app.cli import invoke
from harborrag_app.cli import main as cli
from harborrag_app.operations import Tagged
from harborrag_app.operations.local import LocalOperations
from harborrag_app.operations.schemas.schedules import ScheduleListQuery, SchedulePage
from harborrag_core.contracts.errors import HarborNotFoundError

pytestmark = pytest.mark.unit

_ETAG = 'W/"rev-3"'


@pytest.fixture(autouse=True)
def _hermetic(cli_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(cli_project)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("HARBORRAG_TENANT_ID", "HARBORRAG_OUTPUT", "HARBORRAG_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("HARBORRAG_LOG_LEVEL", raising=False)
    monkeypatch.setattr(logging.getLogger("harborrag"), "handlers", [])


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeOperations:
    operations = FakeOperations()
    monkeypatch.setattr(invoke, "local_operations", serving(operations))
    return operations


@pytest.fixture
def body_file(tmp_path: Path) -> Path:
    path = tmp_path / "schedule.json"
    path.write_text(
        json.dumps(
            {
                "input": {
                    "project_id": "engineering",
                    "connection_id": "jira-main",
                    "mode": "incremental",
                },
                "interval": "PT1H",
            }
        ),
        encoding="utf-8",
    )
    return path


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_create_is_create_only_and_prints_json(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], body_file: Path
) -> None:
    fake.results["put_schedule"] = SAMPLES["put_schedule"]

    code, out, _ = _run(
        capsys, "schedules", "create", "demo-hourly", "-f", str(body_file), "-o", "json"
    )

    assert code == 0
    assert json.loads(out)["schedule_id"] == "demo-hourly"
    [call] = fake.calls
    assert call.operation_id == "put_schedule"
    assert call.args[2].interval == "PT1H"
    assert call.kwargs["preconditions"].if_none_match == "*"


@pytest.mark.parametrize(
    ("interval", "expected"), [("30m", "PT30M"), ("1h", "PT1H"), ("1d", "P1D"), ("PT2H", "PT2H")]
)
def test_create_from_flags(
    fake: FakeOperations,
    capsys: pytest.CaptureFixture[str],
    interval: str,
    expected: str,
) -> None:
    fake.results["put_schedule"] = SAMPLES["put_schedule"]

    code, _, err = _run(
        capsys,
        "schedules",
        "create",
        "demo-hourly",
        "--connection-ref",
        "engineering/jira-main",
        "--interval",
        interval,
    )

    assert code == 0, err
    [call] = fake.calls
    assert call.args[2].input.project_id == "engineering"
    assert call.args[2].input.connection_id == "jira-main"
    assert call.args[2].interval == expected
    assert call.kwargs["preconditions"].if_none_match == "*"


@pytest.mark.parametrize(
    "flags",
    [
        ("--connection-ref", "invalid", "--interval", "1h"),
        ("--connection-ref", "demo/tickets", "--interval", "0h"),
        ("--connection-ref", "demo/tickets", "--interval", "1hour"),
        ("--connection-ref", "demo/tickets"),
        ("--interval", "1h"),
    ],
)
def test_create_rejects_invalid_flags_without_writing(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    code, _, err = _run(capsys, "schedules", "create", "daily", *flags)
    assert code == 2
    assert err
    assert fake.calls == []


def test_create_rejects_file_mixed_with_flags(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], body_file: Path
) -> None:
    code, _, err = _run(
        capsys, "schedules", "create", "daily", "-f", str(body_file), "--interval", "1h"
    )
    assert code == 2
    assert "not both" in err
    assert fake.calls == []


@pytest.mark.parametrize("etag", ["", "   "])
@pytest.mark.parametrize("use_file", [True, False])
def test_update_rejects_blank_etag_before_any_operation(
    fake: FakeOperations,
    capsys: pytest.CaptureFixture[str],
    body_file: Path,
    etag: str,
    use_file: bool,
) -> None:
    options = ("-f", str(body_file)) if use_file else ("--interval", "2h")
    code, _, err = _run(capsys, "schedules", "update", "demo-hourly", *options, "--if-match", etag)
    assert code == 2
    assert "--if-match" in err
    assert fake.calls == []


def test_get_etag_only_prints_raw_tag_for_update(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.results["get_schedule"] = SAMPLES["get_schedule"]
    code, out, err = _run(capsys, "schedules", "get", "demo-hourly", "--etag-only")
    assert code == 0, err
    assert out == f"{_ETAG}\n"


def test_update_reads_etag_then_replaces_schedule(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], body_file: Path
) -> None:
    fake.results.update(
        {"get_schedule": SAMPLES["get_schedule"], "put_schedule": SAMPLES["put_schedule"]}
    )

    code, _, _ = _run(
        capsys, "schedules", "update", "demo-hourly", "-f", str(body_file), "-o", "json"
    )

    assert code == 0
    read, write = fake.calls
    assert (read.operation_id, write.operation_id) == ("get_schedule", "put_schedule")
    assert write.kwargs["preconditions"].if_match == _ETAG


def test_update_with_explicit_etag_skips_the_read(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], body_file: Path
) -> None:
    fake.results["put_schedule"] = SAMPLES["put_schedule"]

    code, _, _ = _run(
        capsys,
        "schedules",
        "update",
        "demo-hourly",
        "-f",
        str(body_file),
        "--if-match",
        _ETAG,
    )

    assert code == 0
    [write] = fake.calls
    assert write.operation_id == "put_schedule"
    assert write.kwargs["preconditions"].if_match == _ETAG


def test_update_interval_preserves_configuration_and_uses_etag(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    original = SAMPLES["get_schedule"]
    assert isinstance(original, Tagged)
    schedule = original.body.model_copy(
        update={"interval": None, "cron": "0 1 * * *", "jitter": "PT5M", "catch_up": True}
    )
    fake.results.update(
        {"get_schedule": Tagged(schedule, _ETAG), "put_schedule": SAMPLES["put_schedule"]}
    )

    code, _, err = _run(capsys, "schedules", "update", "demo-hourly", "--interval", "2h")

    assert code == 0, err
    read, write = fake.calls
    assert (read.operation_id, write.operation_id) == ("get_schedule", "put_schedule")
    body = write.args[2]
    assert (body.interval, body.cron, body.jitter, body.catch_up) == ("PT2H", None, "PT5M", True)
    assert body.input.connection_id == schedule.input.connection_id
    assert write.kwargs["preconditions"].if_match == _ETAG


def test_update_interval_never_creates_a_missing_schedule(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.errors["get_schedule"] = HarborNotFoundError("schedule 'missing' was not found")

    code, _, err = _run(
        capsys,
        "schedules",
        "update",
        "missing",
        "--interval",
        "1h",
        "--if-match",
        "*",
        "-o",
        "json",
    )

    assert code == 3
    assert json.loads(err)["error"]["code"] == "not_found"
    assert [call.operation_id for call in fake.calls] == ["get_schedule"]


def test_invalid_schedule_body_is_a_usage_error_without_a_write(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = tmp_path / "invalid.json"
    path.write_text("{}", encoding="utf-8")

    code, _, err = _run(capsys, "schedules", "create", "demo-hourly", "-f", str(path))

    assert code == 2
    assert "input" in err
    assert fake.calls == []


def test_list_table_shows_schedule_id_and_state(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.results["list_schedules"] = SAMPLES["list_schedules"]

    code, out, _ = _run(capsys, "schedules", "list", "-o", "table")

    assert code == 0
    assert "demo-hourly" in out
    assert "active" in out


def test_pause_rejects_an_overlong_reason(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(capsys, "schedules", "pause", "demo-hourly", "--reason", "x" * 201)

    assert code == 2
    assert "reason" in err
    assert fake.calls == []


def test_schedule_lifecycle_uses_existing_operations(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    body_file: Path,
) -> None:
    service = MockAppService()
    operations = LocalOperations(service)  # type: ignore[arg-type] - in-memory application double

    @asynccontextmanager
    async def local_operations() -> AsyncIterator[LocalOperations]:
        yield operations

    monkeypatch.setattr(invoke, "local_operations", local_operations)

    def command(*args: str) -> object:
        code, out, err = _run(capsys, "schedules", *args, "-y", "-o", "json")
        assert code == 0, err
        return json.loads(out) if out else None

    created = command(
        "create", "demo-hourly", "--connection-ref", "engineering/jira-main", "--interval", "1h"
    )
    assert created["interval"] == "PT1H"
    duplicate_code, _, _ = _run(
        capsys, "schedules", "create", "demo-hourly", "-f", str(body_file), "-y", "-o", "json"
    )
    assert duplicate_code != 0
    assert [item["schedule_id"] for item in command("list", "--all")["items"]] == ["demo-hourly"]
    assert command("get", "demo-hourly")["state"] == "active"
    assert command("update", "demo-hourly", "--interval", "2h")["interval"] == "PT2H"
    assert command("get", "demo-hourly")["interval"] == "PT2H"
    assert command("pause", "demo-hourly", "--reason", "maintenance")["state"] == "paused"
    assert command("get", "demo-hourly")["paused"]["reason"] == "maintenance"
    assert command("trigger", "demo-hourly")["ingestion_id"] == "ing_93"
    assert command("resume", "demo-hourly")["state"] == "active"
    assert command("get", "demo-hourly")["state"] == "active"
    assert command("delete", "demo-hourly") is None
    assert command("list", "--all")["items"] == []
    code, _, err = _run(capsys, "schedules", "get", "demo-hourly", "-o", "json")
    assert code == 3
    assert json.loads(err)["error"]["code"] == "not_found"


def test_invalid_schedule_id_is_rejected_before_operation(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(capsys, "schedules", "get", "UPPERCASE")

    assert code == 2
    assert "1 to 63 lowercase" in err
    assert fake.calls == []


def test_list_all_follows_cursors_and_passes_filters(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class PagedSchedules(FakeOperations):
        def __init__(self) -> None:
            super().__init__()
            sample = SAMPLES["list_schedules"]
            assert isinstance(sample, SchedulePage)
            newer = sample.items[0].model_copy(update={"schedule_id": "newer"})
            older = sample.items[0].model_copy(update={"schedule_id": "older"})
            self.pages = [
                SchedulePage(items=[newer], next_cursor="c1"),
                SchedulePage(items=[older], next_cursor=None),
            ]

        async def list_schedules(self, *args: object, **kwargs: object) -> SchedulePage:
            self.calls.append(Call("list_schedules", args, dict(kwargs)))
            return self.pages.pop(0)

    operations = PagedSchedules()
    monkeypatch.setattr(invoke, "local_operations", serving(operations))

    code, out, _ = _run(
        capsys,
        "schedules",
        "list",
        "--all",
        "--operation",
        "start_ingestion",
        "--state",
        "paused",
        "--connection-ref",
        "engineering/jira-main",
        "-o",
        "json",
    )

    assert code == 0
    page = json.loads(out)
    assert [item["schedule_id"] for item in page["items"]] == ["newer", "older"]
    assert page["next_cursor"] is None
    queries = [call.args[1] for call in operations.calls]
    assert all(isinstance(query, ScheduleListQuery) for query in queries)
    assert all(query.operation == "start_ingestion" for query in queries)
    assert [(query.cursor, query.state, query.connection_ref) for query in queries] == [
        (None, "paused", "engineering/jira-main"),
        ("c1", "paused", "engineering/jira-main"),
    ]


def test_nonexistent_schedule_has_a_meaningful_error(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.errors["get_schedule"] = HarborNotFoundError("schedule 'missing' was not found")

    code, out, err = _run(capsys, "schedules", "get", "missing", "-o", "json")

    assert code == 3
    assert out == ""
    error = json.loads(err)["error"]
    assert error["code"] == "not_found"
    assert "missing" in error["message"]


def test_delete_requires_yes_without_a_terminal(
    fake: FakeOperations,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    code, _, err = _run(capsys, "schedules", "delete", "demo-hourly")

    assert code == 2
    assert "--yes" in err
    assert fake.calls == []
