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
                "project_id": "engineering",
                "source_id": "jira-main",
                "cron": "0 * * * *",
                "timezone": "UTC",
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


def test_create_from_file_and_prints_json(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], body_file: Path
) -> None:
    fake.results["create_schedule"] = SAMPLES["create_schedule"]

    code, out, _ = _run(capsys, "schedules", "create", "-f", str(body_file), "-o", "json")

    assert code == 0
    assert json.loads(out)["schedule_id"] == "demo-hourly"
    [call] = fake.calls
    assert call.operation_id == "create_schedule"
    assert call.args[1].cron == "0 * * * *"
    assert call.args[1].source_id == "jira-main"


def test_create_from_flags(
    fake: FakeOperations,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake.results["create_schedule"] = SAMPLES["create_schedule"]

    code, _, err = _run(
        capsys,
        "schedules",
        "create",
        "--project-id",
        "engineering",
        "--source-id",
        "jira-main",
        "--cron",
        "0 * * * *",
        "--timezone",
        "UTC",
        "--mode",
        "force",
    )

    assert code == 0, err
    [call] = fake.calls
    assert call.args[1].project_id == "engineering"
    assert call.args[1].source_id == "jira-main"
    assert call.args[1].cron == "0 * * * *"
    assert call.args[1].mode == "force"


@pytest.mark.parametrize(
    "flags",
    [
        ("--project-id", "demo", "--source-id", "tickets", "--cron", "0 * * * *"),
        ("--cron", "0 * * * *", "--timezone", "UTC"),
        (
            "--project-id",
            "demo",
            "--source-id",
            "tickets",
            "--cron",
            "0 * * * *",
            "--timezone",
            "UTC",
            "--mode",
            "unknown",
        ),
    ],
)
def test_create_rejects_invalid_flags_without_writing(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    code, _, err = _run(capsys, "schedules", "create", *flags)
    assert code == 2
    assert err
    assert fake.calls == []


def test_create_rejects_file_mixed_with_flags(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str], body_file: Path
) -> None:
    code, _, err = _run(capsys, "schedules", "create", "-f", str(body_file), "--cron", "0 2 * * *")
    assert code == 2
    assert "both" in err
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
    options = ("-f", str(body_file)) if use_file else ("--cron", "0 */2 * * *")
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


def test_update_reads_etag_then_patches_schedule(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.results.update(
        {"get_schedule": SAMPLES["get_schedule"], "patch_schedule": SAMPLES["patch_schedule"]}
    )

    code, _, _ = _run(
        capsys, "schedules", "update", "demo-hourly", "--cron", "0 */2 * * *", "-o", "json"
    )

    assert code == 0
    read, write = fake.calls
    assert (read.operation_id, write.operation_id) == ("get_schedule", "patch_schedule")
    assert write.args[2].cron == "0 */2 * * *"
    assert write.kwargs["preconditions"].if_match == _ETAG


def test_update_with_explicit_etag_skips_the_read(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.results["patch_schedule"] = SAMPLES["patch_schedule"]

    code, _, _ = _run(
        capsys,
        "schedules",
        "update",
        "demo-hourly",
        "--mode",
        "force",
        "--if-match",
        _ETAG,
    )

    assert code == 0
    [write] = fake.calls
    assert write.operation_id == "patch_schedule"
    assert write.args[2].mode == "force"
    assert write.kwargs["preconditions"].if_match == _ETAG


def test_update_never_creates_a_missing_schedule(
    fake: FakeOperations, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.errors["get_schedule"] = HarborNotFoundError("schedule 'missing' was not found")

    code, _, err = _run(
        capsys,
        "schedules",
        "update",
        "missing",
        "--cron",
        "0 * * * *",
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

    code, _, err = _run(capsys, "schedules", "create", "-f", str(path))

    assert code == 2
    assert "source_id" in err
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
        "create",
        "--project-id",
        "engineering",
        "--source-id",
        "jira-main",
        "--cron",
        "0 * * * *",
        "--timezone",
        "UTC",
    )
    schedule_id = created["schedule_id"]
    assert created["cron"] == "0 * * * *"
    duplicate_code, _, _ = _run(
        capsys, "schedules", "create", "-f", str(body_file), "-y", "-o", "json"
    )
    assert duplicate_code != 0
    assert [item["schedule_id"] for item in command("list", "--all")["items"]] == [schedule_id]
    assert command("get", schedule_id)["state"] == "active"
    assert command("update", schedule_id, "--cron", "0 */2 * * *")["cron"] == "0 */2 * * *"
    assert command("get", schedule_id)["cron"] == "0 */2 * * *"
    assert command("pause", schedule_id, "--reason", "maintenance")["state"] == "paused"
    assert command("get", schedule_id)["paused"]["reason"] == "maintenance"
    assert command("trigger", schedule_id)["ingestion_id"] == "ing_93"
    assert command("resume", schedule_id)["state"] == "active"
    assert command("get", schedule_id)["state"] == "active"
    assert command("delete", schedule_id) is None
    assert command("list", "--all")["items"] == []
    code, _, err = _run(capsys, "schedules", "get", schedule_id, "-o", "json")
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
