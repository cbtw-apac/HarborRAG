"""MCP reader keys are issued to a private file and administered without exposing secrets."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from harborrag_app.cli.commands import auth_keys
from harborrag_app.cli.main import app, main
from harborrag_core.security.api_keys import parse_key
from harborrag_engine.security import CreatedKey
from harborrag_runtime.security import api_key_operations

EXPIRES = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _schema_present(monkeypatch):
    """Every command checks the key table first; assume it exists unless a test says otherwise."""

    monkeypatch.setattr(api_key_operations, "ensure_key_schema", AsyncMock(return_value=False))


@pytest.fixture(autouse=True)
def _management_dsn(tmp_path: Path, monkeypatch) -> Path:
    """Every command refuses to start without a management DSN file."""

    dsn_file = tmp_path / "management.dsn"
    dsn_file.write_text("sqlite+aiosqlite:///:memory:\n", encoding="utf-8")
    dsn_file.chmod(0o600)  # the CLI refuses a DSN file other users can read
    monkeypatch.setenv(auth_keys.MANAGEMENT_DSN_FILE_ENV, str(dsn_file))
    monkeypatch.setattr("harborrag_app.cli.project.find_legacy_checkout", lambda *a, **k: None)
    return dsn_file


def _error(result) -> dict:
    """The ``error`` object of the common envelope; stderr holds nothing else."""

    return json.loads(result.stderr)["error"]


def _created() -> CreatedKey:
    return CreatedKey(
        key_id="0123456789abcdef01234567",
        tenant_id="engineering",
        owner="user-demo",
        name="demo-laptop",
        expires_at=EXPIRES,
        raw_key="hrk_dev_v1_0123456789abcdef01234567." + "a" * 43,
    )


def test_help_lists_the_three_commands():
    result = CliRunner().invoke(app, ["auth", "keys", "--help"])

    assert result.exit_code == 0
    for name in ("create", "list", "revoke"):
        assert name in result.stdout


@pytest.mark.parametrize(
    ("text", "expected"),
    [("90d", timedelta(days=90)), ("12h", timedelta(hours=12)), ("30m", timedelta(minutes=30))],
)
def test_duration_forms(text, expected):
    assert auth_keys.parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "90", "1w", "d", "-1d"])
def test_bad_durations_are_rejected(text):
    with pytest.raises(Exception, match="d, h or m"):
        auth_keys.parse_duration(text)


def test_create_writes_the_secret_to_a_private_file_and_prints_only_safe_fields(
    tmp_path: Path, monkeypatch
):
    create = AsyncMock(return_value=_created())
    monkeypatch.setattr(api_key_operations, "create_key", create)
    monkeypatch.setattr(auth_keys, "operator_identity", lambda: "op@host")
    output = tmp_path / "demo-laptop.key"

    result = CliRunner().invoke(
        app,
        [
            "auth", "keys", "create",
            "--tenant", "engineering",
            "--owner", "user-demo",
            "--name", "demo-laptop",
            "--expires-in", "30d",
            "--secret-output", str(output),
        ],
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["key_id"] == "0123456789abcdef01234567"
    assert "ok" not in payload and "data" not in payload
    assert "hrk_" not in result.stdout
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    written = output.read_text(encoding="ascii").strip()
    assert parse_key(written) is not None and written == _created().raw_key
    assert create.call_args.kwargs == {
        "operator": "op@host",
        "tenant_id": "engineering",
        "owner": "user-demo",
        "name": "demo-laptop",
        "lifetime": timedelta(days=30),
    }


@pytest.mark.parametrize("output_format", ["table", "yaml", "json"])
def test_create_never_prints_the_secret_in_any_format(tmp_path: Path, monkeypatch, output_format):
    monkeypatch.setattr(api_key_operations, "create_key", AsyncMock(return_value=_created()))
    output = tmp_path / "demo-laptop.key"

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "engineering", "--owner", "user-demo",
         "--name", "demo-laptop", "--expires-in", "30d", "--secret-output", str(output),
         "-o", output_format],
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert "hrk_" not in result.stdout
    assert "hrk_" not in result.stderr
    assert output.read_text(encoding="ascii").strip() == _created().raw_key


def test_a_failure_leaves_stderr_as_the_error_envelope_alone(monkeypatch):
    from harborrag_engine.security import ApiKeyPolicyError

    monkeypatch.setattr("harborrag_app.cli.project.find_legacy_checkout", lambda *a, **k: None)
    monkeypatch.delenv("HARBORRAG_CONTROL_DB_URL", raising=False)
    monkeypatch.delenv("HARBORRAG_LOG_LEVEL", raising=False)
    monkeypatch.setattr(
        api_key_operations, "list_keys", AsyncMock(side_effect=ApiKeyPolicyError("rejected"))
    )

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 2
    assert _error(result)["code"] == "validation_error"
    assert "SQLite" not in result.stderr


def test_a_failed_migration_run_leaves_stderr_as_the_error_envelope_alone(
    tmp_path: Path, monkeypatch
):
    from harborrag_engine.security import ApiKeyPolicyError

    monkeypatch.delenv("HARBORRAG_LOG_LEVEL", raising=False)
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", AsyncMock(return_value=True))
    monkeypatch.setattr(
        api_key_operations, "create_key", AsyncMock(side_effect=ApiKeyPolicyError("rejected"))
    )

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-demo", "--name", "k",
         "--expires-in", "1d", "--secret-output", str(tmp_path / "k.key"), "--migrate",
         "-o", "json"],
    )  # fmt: skip

    assert result.exit_code == 2
    assert _error(result)["code"] == "validation_error"


def test_create_refuses_an_existing_output_file_before_touching_the_store(
    tmp_path: Path, monkeypatch
):
    create = AsyncMock(return_value=_created())
    monkeypatch.setattr(api_key_operations, "create_key", create)
    output = tmp_path / "exists.key"
    output.write_text("old\n", encoding="utf-8")

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-x", "--name", "k",
         "--expires-in", "1d", "--secret-output", str(output)],
    )  # fmt: skip

    assert result.exit_code != 0
    assert "already exists" in result.output
    create.assert_not_called()
    assert output.read_text(encoding="utf-8") == "old\n"


def test_a_failed_secret_write_revokes_the_key_it_just_created(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(api_key_operations, "create_key", AsyncMock(return_value=_created()))
    revoke = AsyncMock(return_value=True)
    monkeypatch.setattr(api_key_operations, "revoke_key", revoke)
    monkeypatch.setattr(auth_keys, "operator_identity", lambda: "op@host")

    def explode(path: Path, secret: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(auth_keys, "write_secret_file", explode)

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-x", "--name", "k",
         "--expires-in", "1d", "--secret-output", str(tmp_path / "new.key")],
    )  # fmt: skip

    assert result.exit_code == 1
    assert revoke.call_args.kwargs["key_id"] == "0123456789abcdef01234567"
    assert revoke.call_args.kwargs["reason"] == "secret delivery failed"
    assert _error(result)["details"] == {"key_id": "0123456789abcdef01234567"}
    assert "hrk_" not in result.output


def test_list_delegates_and_shows_no_secret_material(monkeypatch):
    monkeypatch.setattr(auth_keys, "operator_identity", lambda: "op@host")
    rows = [
        {"key_id": "0" * 24, "name": "laptop", "owner": "user-demo", "state": "active"},
        {"key_id": "1" * 24, "name": "old", "owner": "user-demo", "state": "revoked"},
    ]
    listing = AsyncMock(return_value=rows)
    monkeypatch.setattr(api_key_operations, "list_keys", listing)

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "engineering"])

    assert result.exit_code == 0
    assert json.loads(result.stdout)["keys"] == rows
    assert "secret_hash" not in result.stdout
    assert listing.call_args.kwargs == {"operator": "op@host", "tenant_id": "engineering"}


def test_revoke_by_id_is_idempotent_and_by_owner_reports_ids(monkeypatch):
    monkeypatch.setattr(auth_keys, "operator_identity", lambda: "op@host")
    revoke = AsyncMock(side_effect=["revoked", "already_revoked"])
    monkeypatch.setattr(api_key_operations, "revoke_key", revoke)

    first = CliRunner().invoke(
        app, ["auth", "keys", "revoke", "--key-id", "0" * 24, "--reason", "lost"]
    )
    second = CliRunner().invoke(
        app, ["auth", "keys", "revoke", "--key-id", "0" * 24, "--reason", "lost"]
    )

    assert first.exit_code == 0 and json.loads(first.stdout)["revoked"] == ["0" * 24]
    assert second.exit_code == 0 and json.loads(second.stdout)["already_revoked"] is True

    by_owner = AsyncMock(return_value=["a" * 24, "b" * 24])
    monkeypatch.setattr(api_key_operations, "revoke_owner", by_owner)
    result = CliRunner().invoke(
        app,
        ["auth", "keys", "revoke", "--tenant", "engineering", "--owner", "user-demo", "--reason", "left"],
    )  # fmt: skip
    assert result.exit_code == 0
    # Same shape as the empty case: the revoked ids and how many active keys they were.
    assert json.loads(result.stdout) == {"revoked": ["a" * 24, "b" * 24], "active_keys": 2}
    assert by_owner.call_args.kwargs["operator"] == "op@host"


def test_revoke_owner_needs_an_explicit_tenant_whatever_the_environment_says(monkeypatch):
    monkeypatch.setenv("HARBORRAG_TENANT_ID", "engineering")
    by_owner = AsyncMock(return_value=[])
    monkeypatch.setattr(api_key_operations, "revoke_owner", by_owner)

    result = CliRunner().invoke(
        app, ["auth", "keys", "revoke", "--owner", "user-demo", "--reason", "left"]
    )

    assert result.exit_code != 0
    assert "explicit --tenant" in re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    by_owner.assert_not_called()


def test_revoke_help_says_the_tenant_is_explicit():
    result = CliRunner().invoke(app, ["auth", "keys", "revoke", "--help"])

    text = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.stdout).split())
    assert "Required with --owner" in text
    assert "default: the profile" not in text


def test_revoke_requires_exactly_one_selector():
    result = CliRunner().invoke(app, ["auth", "keys", "revoke", "--reason", "x"])
    assert result.exit_code != 0
    # Rich colours the usage error on CI (GITHUB_ACTIONS forces a terminal), which
    # splits "--key-id" with escape codes; compare the text a reader sees.
    assert "--key-id" in re.sub(r"\x1b\[[0-9;]*m", "", result.output)


def test_unexpected_errors_are_reported_without_their_text(monkeypatch):
    monkeypatch.setattr(
        api_key_operations,
        "list_keys",
        AsyncMock(side_effect=RuntimeError("postgresql://user:hunter2@db/x")),
    )

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    assert result.exit_code == 1
    assert _error(result)["code"] == "internal_error"
    assert "hunter2" not in result.stderr


def test_secret_file_is_created_exclusively(tmp_path: Path):
    target = tmp_path / "k.key"
    auth_keys.write_secret_file(target, "secret")

    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    with pytest.raises(FileExistsError):
        auth_keys.write_secret_file(target, "again")


def test_an_absurd_duration_is_a_usage_error_not_a_traceback():
    # timedelta(days=99999999999) raises OverflowError; the bounded pattern
    # turns that into the same usage error as any other malformed value.
    with pytest.raises(Exception, match="d, h or m"):
        auth_keys.parse_duration("99999999999d")


def test_settings_failures_use_the_common_error_envelope(monkeypatch):
    from harborrag_runtime.config import settings as settings_module

    def broken(*args, **kwargs):
        raise ValueError("HARBORRAG_CONTROL_DB_URL=postgresql://u:hunter2@db/x is invalid")

    monkeypatch.setattr(settings_module, "RuntimeSettings", broken)

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    assert result.exit_code == 1
    assert _error(result)["code"] == "internal_error"
    assert "hunter2" not in result.output


def test_create_defaults_to_a_private_key_directory_it_creates(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", AsyncMock(return_value=False))
    monkeypatch.setattr(api_key_operations, "create_key", AsyncMock(return_value=_created()))
    monkeypatch.setattr(auth_keys, "operator_identity", lambda: "op@host")

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-demo",
         "--name", "demo-laptop", "--expires-in", "1d"],
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    key_dir = tmp_path / ".harborrag" / "keys"
    key_file = key_dir / "demo-laptop.key"
    assert json.loads(result.stdout)["secret_written_to"] == str(key_file)
    assert stat.S_IMODE(key_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert key_file.read_text(encoding="ascii").strip() == _created().raw_key


def test_create_makes_a_missing_secret_output_directory(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", AsyncMock(return_value=False))
    monkeypatch.setattr(api_key_operations, "create_key", AsyncMock(return_value=_created()))
    output = tmp_path / "private" / "nested" / "demo-laptop.key"

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-demo", "--name", "k",
         "--expires-in", "1d", "--secret-output", str(output)],
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert stat.S_IMODE(output.parent.stat().st_mode) == 0o700
    assert output.exists()


def test_create_migrate_flag_reaches_the_schema_check_before_issuing(
    tmp_path: Path, monkeypatch, caplog
):
    calls: list[str] = []
    ensure = AsyncMock(side_effect=lambda *a, **k: calls.append("ensure") or True)
    create = AsyncMock(side_effect=lambda *a, **k: calls.append("create") or _created())
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", ensure)
    monkeypatch.setattr(api_key_operations, "create_key", create)

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-demo", "--name", "k",
         "--expires-in", "1d", "--secret-output", str(tmp_path / "k.key"), "--migrate"],
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert calls == ["ensure", "create"]
    assert ensure.call_args.kwargs == {"migrate": True}
    assert "applied the pending control-plane migrations" in caplog.text


def test_missing_schema_is_reported_with_the_fix(monkeypatch):
    from harborrag_runtime.security.api_key_operations import ApiKeySchemaMissing

    monkeypatch.setattr(
        api_key_operations, "ensure_key_schema", AsyncMock(side_effect=ApiKeySchemaMissing())
    )

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    assert result.exit_code == 6
    error = _error(result)
    assert error["code"] == "not_ready"
    assert "--migrate" in error["message"]


def test_settings_come_from_the_checkout_unless_exported(tmp_path: Path, monkeypatch):
    (tmp_path / "env").mkdir()
    (tmp_path / "env/.env.database").write_text(
        'POSTGRES_USER=owner\nPOSTGRES_PASSWORD="hunter2"\nPOSTGRES_DB=harbor\n', encoding="utf-8"
    )
    (tmp_path / "env/.env.api").write_text("HARBORRAG_ENV=prod\n", encoding="utf-8")
    monkeypatch.delenv("HARBORRAG_CONTROL_DB_URL", raising=False)
    monkeypatch.delenv("HARBORRAG_ENV", raising=False)

    # The control database never comes from the checkout: the management DSN file supplies it.
    assert auth_keys.settings_overrides(tmp_path) == {"env": "prod"}
    assert auth_keys.settings_overrides(None) == {}

    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", "postgresql+asyncpg://x:y@db/z")
    monkeypatch.setenv("HARBORRAG_ENV", "dev")
    assert auth_keys.settings_overrides(tmp_path) == {}


def test_the_management_dsn_comes_from_the_file_and_beats_the_control_db_env(monkeypatch):
    monkeypatch.setenv("HARBORRAG_CONTROL_DB_URL", "postgresql+asyncpg://other:x@db/other")
    seen: dict[str, str] = {}

    async def fake_list(settings, *, operator, tenant_id):
        seen["dsn"] = settings.control_db_url.get_secret_value()
        return []

    monkeypatch.setattr(api_key_operations, "list_keys", fake_list)

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    assert result.exit_code == 0, result.stderr
    assert seen["dsn"] == "sqlite+aiosqlite:///:memory:"


def test_a_missing_dsn_variable_refuses_to_start(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(auth_keys.MANAGEMENT_DSN_FILE_ENV)
    create = AsyncMock(return_value=_created())
    monkeypatch.setattr(api_key_operations, "create_key", create)
    output = tmp_path / "private" / "k.key"

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-demo", "--name", "k",
         "--expires-in", "1d", "--secret-output", str(output), "-o", "json"],
    )  # fmt: skip

    assert result.exit_code == 1
    assert auth_keys.MANAGEMENT_DSN_FILE_ENV in _error(result)["message"]
    create.assert_not_called()
    assert not output.parent.exists()  # refused before any filesystem work


def test_an_empty_dsn_file_refuses_to_start(_management_dsn: Path):
    _management_dsn.write_text("  \n", encoding="utf-8")

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    assert "is empty" in _error(result)["message"]


@pytest.mark.skipif(os.name == "nt", reason="Windows reports a synthetic st_mode")
@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o660])
def test_a_dsn_file_readable_by_other_users_refuses_to_start(_management_dsn: Path, mode: int):
    _management_dsn.chmod(mode)

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    assert "0600" in _error(result)["message"]
    assert "sqlite" not in result.stderr  # the credential is never echoed


def test_an_unreadable_dsn_file_reports_only_the_error_type(tmp_path: Path, monkeypatch):
    monkeypatch.setenv(auth_keys.MANAGEMENT_DSN_FILE_ENV, str(tmp_path / "absent.dsn"))

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    assert _error(result)["message"].endswith("FileNotFoundError")
    assert "absent.dsn" not in result.stderr


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX FIFOs")
def test_a_dsn_fifo_is_refused_without_blocking(tmp_path: Path, monkeypatch):
    fifo = tmp_path / "management.fifo"
    os.mkfifo(fifo, 0o600)
    monkeypatch.setenv(auth_keys.MANAGEMENT_DSN_FILE_ENV, str(fifo))

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    assert "not a regular file" in _error(result)["message"]


def test_a_dsn_directory_is_refused(tmp_path: Path, monkeypatch):
    directory = tmp_path / "dsn-dir"
    directory.mkdir(mode=0o700)
    monkeypatch.setenv(auth_keys.MANAGEMENT_DSN_FILE_ENV, str(directory))

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    message = _error(result)["message"]
    assert "not a regular file" in message or message.endswith("Error")
    assert "dsn-dir" not in result.stderr


def test_a_dsn_file_that_is_not_utf8_is_a_configuration_error(_management_dsn: Path):
    _management_dsn.write_bytes(b"postgresql://u:\xff\xfe@db/x\n")

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    error = _error(result)
    assert error["code"] == "internal_error"
    assert error["message"].endswith("is not UTF-8 text")
    assert "db/x" not in result.stderr


def test_a_sqlite_dsn_is_warned_about(monkeypatch, caplog):
    monkeypatch.setattr(api_key_operations, "list_keys", AsyncMock(return_value=[]))

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    assert result.exit_code == 0, result.stderr
    assert "names a local SQLite database" in caplog.text
    assert auth_keys.MANAGEMENT_DSN_FILE_ENV in caplog.text
    assert ":memory:" not in caplog.text  # the DSN itself is never logged
    assert json.loads(result.stdout) == {"keys": []}


@pytest.mark.unit
def test_the_sqlite_hint_reaches_stderr_when_the_command_fails(
    cli_project: Path, _management_dsn: Path, monkeypatch, capsys
):
    monkeypatch.chdir(cli_project)
    monkeypatch.setenv(auth_keys.MANAGEMENT_DSN_FILE_ENV, str(_management_dsn))
    monkeypatch.setattr(logging.getLogger("harborrag"), "handlers", [])
    monkeypatch.delenv("HARBORRAG_LOG_LEVEL", raising=False)
    monkeypatch.setattr(
        api_key_operations,
        "ensure_key_schema",
        AsyncMock(side_effect=api_key_operations.ApiKeySchemaMissing("no key table")),
    )

    code = main(["auth", "keys", "list", "--tenant", "t"])

    err = capsys.readouterr().err
    assert code == 6
    assert "names a local SQLite database" in err
    assert "not_ready" in err


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX user IDs")
def test_an_operator_without_a_user_name_is_recorded_by_uid(monkeypatch):
    def no_passwd_entry() -> str:
        raise KeyError("getpwuid(): uid not found")

    monkeypatch.setattr(auth_keys.getpass, "getuser", no_passwd_entry)
    monkeypatch.setattr(auth_keys.socket, "gethostname", lambda: "host")

    assert auth_keys.operator_identity() == f"uid-{os.getuid()}@host"


def test_list_works_for_a_user_with_no_passwd_entry(monkeypatch):
    def no_passwd_entry() -> str:
        raise KeyError("getpwuid(): uid not found")

    monkeypatch.setattr(auth_keys.getpass, "getuser", no_passwd_entry)
    listing = AsyncMock(return_value=[])
    monkeypatch.setattr(api_key_operations, "list_keys", listing)

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 0, result.output
    assert listing.call_args.kwargs["operator"].endswith(f"@{auth_keys.socket.gethostname()}")


@pytest.mark.parametrize("name", ["../escape", "nested/k"])
def test_a_path_like_name_is_refused_before_any_directory_is_made(
    tmp_path: Path, monkeypatch, name: str
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    create = AsyncMock(return_value=_created())
    monkeypatch.setattr(api_key_operations, "create_key", create)

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-demo", "--name", name,
         "--expires-in", "1d", "-o", "json"],
    )  # fmt: skip

    assert result.exit_code == 2
    assert _error(result)["code"] == "validation_error"
    create.assert_not_called()
    assert not (home / ".harborrag").exists()


def test_an_absolute_name_creates_nothing_outside_the_key_directory(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    outside = tmp_path / "srv" / "new"
    monkeypatch.setattr(api_key_operations, "create_key", AsyncMock(return_value=_created()))

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-demo",
         "--name", str(outside / "k"), "--expires-in", "1d", "-o", "json"],
    )  # fmt: skip

    assert result.exit_code == 2
    assert not outside.exists() and not (tmp_path / "srv").exists()


def test_policy_violations_show_the_rule(tmp_path: Path, monkeypatch):
    from harborrag_engine.security import ApiKeyPolicyError

    monkeypatch.setattr(
        api_key_operations,
        "create_key",
        AsyncMock(side_effect=ApiKeyPolicyError("lifetime must not exceed 7 days in dev")),
    )

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-demo", "--name", "k",
         "--expires-in", "30d", "--secret-output", str(tmp_path / "k.key")],
    )  # fmt: skip

    assert result.exit_code == 2
    error = _error(result)
    assert error["code"] == "validation_error"
    assert error["message"] == "lifetime must not exceed 7 days in dev"
    assert not (tmp_path / "k.key").exists()


def test_an_unknown_tenant_is_reported_by_its_own_code(tmp_path: Path, monkeypatch):
    from harborrag_engine.security import TenantNotFound

    message = (
        "tenant_id names no known tenant: it has no project, connection, settings or ingestion yet"
    )
    monkeypatch.setattr(
        api_key_operations, "create_key", AsyncMock(side_effect=TenantNotFound(message))
    )

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "typo", "--owner", "user-demo", "--name", "k",
         "--expires-in", "1d", "--secret-output", str(tmp_path / "k.key"), "-o", "json"],
    )  # fmt: skip

    assert result.exit_code == 2
    error = _error(result)
    assert (error["code"], error["message"]) == ("reference_not_found", message)
    assert not (tmp_path / "k.key").exists()


def test_constraint_rejection_is_explained_without_values(monkeypatch):
    from sqlalchemy.exc import IntegrityError

    from harborrag_runtime.security.api_key_operations import ApiKeyRejected

    # The runtime wraps IntegrityError; the CLI must also survive a raw one.
    monkeypatch.setattr(
        api_key_operations,
        "list_keys",
        AsyncMock(side_effect=ApiKeyRejected()),
    )
    wrapped = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])
    monkeypatch.setattr(
        api_key_operations,
        "list_keys",
        AsyncMock(
            side_effect=IntegrityError(
                "INSERT ... hunter2", {"secret_hash": "hunter2"}, Exception("hunter2")
            )
        ),
    )
    raw = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    for result in (wrapped, raw):
        assert result.exit_code == 4
        error = _error(result)
        assert error["code"] == "invalid_state"
        assert "--migrate" in error["message"]
        assert "hunter2" not in result.output


def test_unstamped_schema_is_reported_with_the_fix(monkeypatch):
    from harborrag_runtime.security.api_key_operations import ApiKeySchemaUnstamped

    monkeypatch.setattr(
        api_key_operations,
        "ensure_key_schema",
        AsyncMock(side_effect=ApiKeySchemaUnstamped("sqlite:///x")),
    )

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-x", "--name", "k",
         "--expires-in", "1d", "--migrate"],
    )  # fmt: skip

    error = _error(result)
    assert result.exit_code == 6
    assert error["code"] == "not_ready"
    assert "no migration stamp" in error["message"] and "alembic" in error["message"]


def test_schema_behind_head_is_reported_with_the_fix(monkeypatch):
    from harborrag_runtime.security.api_key_operations import ApiKeySchemaBehind

    monkeypatch.setattr(
        api_key_operations,
        "ensure_key_schema",
        AsyncMock(side_effect=ApiKeySchemaBehind("sqlite:///x", "0039", "0040")),
    )

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--tenant", "t", "--owner", "user-x", "--name", "k",
         "--expires-in", "1d"],
    )  # fmt: skip

    error = _error(result)
    assert result.exit_code == 6
    assert error["code"] == "not_ready"
    assert "0039" in error["message"] and "--migrate" in error["message"]


def test_an_unavailable_key_store_is_named_without_its_cause(monkeypatch):
    from harborrag_core.ports.api_keys import AuthStoreUnavailable

    monkeypatch.setattr(
        api_key_operations,
        "list_keys",
        AsyncMock(side_effect=AuthStoreUnavailable("MCP key store is unavailable")),
    )

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    assert result.exit_code == 6
    error = _error(result)
    assert (error["code"], error["message"]) == (
        "dependency_unavailable",
        "MCP key store is unavailable",
    )


def test_revoking_an_unknown_key_is_not_found(monkeypatch):
    monkeypatch.setattr(api_key_operations, "revoke_key", AsyncMock(return_value="not_found"))

    result = CliRunner().invoke(
        app, ["auth", "keys", "revoke", "--key-id", "f" * 24, "--reason", "lost"]
    )

    assert result.exit_code == 3
    assert _error(result)["code"] == "not_found"


def test_revoke_by_owner_with_only_expired_keys_says_so(monkeypatch):
    monkeypatch.setattr(api_key_operations, "revoke_owner", AsyncMock(return_value=[]))

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "revoke", "--tenant", "t", "--owner", "user-demo", "--reason", "left"],
    )

    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["revoked"] == [] and data["active_keys"] == 0
    assert "already_revoked" not in data


def test_settings_validation_detail_names_the_dsn_file(_management_dsn: Path, monkeypatch):
    # A rule the DSN breaks names the DSN file, never the value, and not the
    # HARBORRAG_CONTROL_DB_URL variable the file overrides.
    monkeypatch.setenv("HARBORRAG_ENV", "staging")
    _management_dsn.write_text("sqlite+aiosqlite:///hunter2.db\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    message = _error(result)["message"]
    assert auth_keys.MANAGEMENT_DSN_FILE_ENV in message and "SQLite" in message
    assert "HARBORRAG_CONTROL_DB_URL" not in message
    assert "hunter2" not in result.output


def test_a_settings_error_the_dsn_did_not_cause_keeps_its_own_detail(monkeypatch):
    monkeypatch.setenv("HARBORRAG_ENV", "qa")

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    message = _error(result)["message"]
    assert "env" in message and auth_keys.MANAGEMENT_DSN_FILE_ENV not in message


def test_list_honours_the_output_option(monkeypatch):
    rows = [{"key_id": "0" * 24, "name": "laptop", "owner": "user-demo", "state": "active"}]
    monkeypatch.setattr(api_key_operations, "list_keys", AsyncMock(return_value=rows))

    as_yaml = CliRunner().invoke(app, ["auth", "keys", "list", "-o", "yaml"])
    as_table = CliRunner().invoke(app, ["auth", "keys", "list", "-o", "table"])

    assert as_yaml.exit_code == 0 and as_table.exit_code == 0
    assert "keys:" in as_yaml.stdout and "key_id" in as_yaml.stdout
    assert "laptop" in as_table.stdout and not as_table.stdout.lstrip().startswith("{")


def test_list_defaults_the_tenant_like_the_resource_commands(monkeypatch):
    listing = AsyncMock(return_value=[])
    monkeypatch.setattr(api_key_operations, "list_keys", listing)
    monkeypatch.delenv("HARBORRAG_TENANT_ID", raising=False)

    CliRunner().invoke(app, ["auth", "keys", "list"])
    monkeypatch.setenv("HARBORRAG_TENANT_ID", "engineering")
    CliRunner().invoke(app, ["auth", "keys", "list"])

    assert [call.kwargs["tenant_id"] for call in listing.call_args_list] == [
        "DEFAULT",
        "engineering",
    ]


@pytest.mark.unit
def test_create_needs_an_explicit_tenant_whatever_the_environment_says(tmp_path: Path, monkeypatch):
    create = AsyncMock(return_value=_created())
    monkeypatch.setattr(api_key_operations, "create_key", create)
    monkeypatch.setenv("HARBORRAG_TENANT_ID", "engineering")
    secret_output = tmp_path / "a.key"

    result = CliRunner().invoke(
        app,
        ["auth", "keys", "create", "--owner", "user-demo", "--name", "k", "--expires-in", "1d",
         "--secret-output", str(secret_output)],
    )  # fmt: skip

    assert result.exit_code == 2
    assert "explicit --tenant" in re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    create.assert_not_called()
    assert not secret_output.exists()


@pytest.mark.unit
def test_create_help_says_the_tenant_is_explicit():
    result = CliRunner().invoke(app, ["auth", "keys", "create", "--help"])

    text = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.stdout).split())
    assert "required. Never defaults" in text
