"""API keys are listed and revoked from the CLI without exposing hashes or secrets."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from datetime import timedelta
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import AsyncMock

import pytest
from click.testing import Result
from typer.testing import CliRunner

from harborrag_app.cli.commands import auth_keys
from harborrag_app.cli.main import app, main
from harborrag_runtime.security import api_key_operations

pytestmark = pytest.mark.unit

_ESCAPES = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture(autouse=True)
def _schema_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """Assume the key table exists, which every command checks first.

    A test that needs it missing says so.
    """
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", AsyncMock(return_value=False))


@pytest.fixture(autouse=True)
def _management_dsn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every command refuses to start without a management DSN file."""

    dsn_file = tmp_path / "management.dsn"
    dsn_file.write_text("sqlite+aiosqlite:///:memory:\n", encoding="utf-8")
    dsn_file.chmod(0o600)  # the CLI refuses a DSN file other users can read
    monkeypatch.setenv(auth_keys.MANAGEMENT_DSN_FILE_ENV, str(dsn_file))
    monkeypatch.setattr("harborrag_app.cli.project.find_legacy_checkout", lambda *a, **k: None)
    return dsn_file


def _error(result: Result) -> dict[str, Any]:
    """Return the ``error`` object of the common envelope, which is all stderr holds."""
    return json.loads(result.stderr)["error"]


def _plain(text: str) -> str:
    """The text a reader sees: Rich colour codes removed and whitespace collapsed."""
    return " ".join(_ESCAPES.sub("", text).split())


def test_help_lists_the_two_commands() -> None:
    """``auth keys`` has ``list`` and ``revoke``; ``create`` is gone."""
    result = CliRunner().invoke(app, ["auth", "keys", "--help"])
    create = CliRunner().invoke(app, ["auth", "keys", "create", "--help"])

    assert result.exit_code == 0
    for name in ("list", "revoke"):
        assert name in result.stdout
    assert create.exit_code == 2
    assert "No such command 'create'" in _plain(create.output)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("90d", timedelta(days=90)), ("12h", timedelta(hours=12)), ("30m", timedelta(minutes=30))],
)
def test_duration_forms(text: str, expected: timedelta) -> None:
    """A number followed by d, h or m is a lifetime."""
    assert auth_keys.parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "90", "1w", "d", "-1d"])
def test_bad_durations_are_rejected(text: str) -> None:
    """Anything else is a usage error that shows the accepted forms."""
    with pytest.raises(Exception, match="d, h or m"):
        auth_keys.parse_duration(text)


def test_a_failure_leaves_stderr_as_the_error_envelope_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Held operator notices are dropped when the command fails."""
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


def test_list_delegates_and_shows_no_secret_material(monkeypatch: pytest.MonkeyPatch) -> None:
    """``list`` prints the runtime's safe view of each key."""
    monkeypatch.setattr(auth_keys, "operator_identity", lambda: "op@host")
    rows = [
        {"key_id": "0" * 24, "name": "laptop", "owner": "user:usr_demo", "state": "active"},
        {"key_id": "1" * 24, "name": "old", "owner": "user-demo", "state": "revoked"},
    ]
    listing = AsyncMock(return_value=rows)
    monkeypatch.setattr(api_key_operations, "list_keys", listing)

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "engineering"])

    assert result.exit_code == 0
    assert json.loads(result.stdout)["keys"] == rows
    assert "secret_hash" not in result.stdout
    assert listing.call_args.kwargs == {"operator": "op@host", "tenant_id": "engineering"}


def test_revoke_by_id_is_idempotent_and_by_owner_reports_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Revoking a key twice succeeds twice, and revoking by owner lists the keys it revoked."""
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
    assert json.loads(result.stdout) == {"revoked": ["a" * 24, "b" * 24], "active_keys": 2}
    assert by_owner.call_args.kwargs["operator"] == "op@host"


def test_revoke_owner_needs_an_explicit_tenant_whatever_the_environment_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--owner`` never falls back to ``HARBORRAG_TENANT_ID``."""
    monkeypatch.setenv("HARBORRAG_TENANT_ID", "engineering")
    by_owner = AsyncMock(return_value=[])
    monkeypatch.setattr(api_key_operations, "revoke_owner", by_owner)

    result = CliRunner().invoke(
        app, ["auth", "keys", "revoke", "--owner", "user-demo", "--reason", "left"]
    )

    assert result.exit_code != 0
    assert "explicit --tenant" in _ESCAPES.sub("", result.output)
    by_owner.assert_not_called()


def test_revoke_help_says_the_tenant_is_explicit() -> None:
    """The ``--tenant`` help says it is required with ``--owner`` and never defaults."""
    result = CliRunner().invoke(app, ["auth", "keys", "revoke", "--help"])

    text = _plain(result.stdout)
    assert "Required with --owner" in text
    assert "default: the profile" not in text


def test_revoke_help_names_the_owner_forms() -> None:
    """The ``--owner`` help names the three forms an owner takes."""
    result = CliRunner().invoke(app, ["auth", "keys", "revoke", "--help"])

    assert "user:<user_id>, group:<group_id>, or a migrated key's old owner" in _plain(
        result.stdout
    )


def test_revoke_requires_exactly_one_selector() -> None:
    """``revoke`` without ``--key-id`` or ``--owner`` is a usage error naming the selectors."""
    result = CliRunner().invoke(app, ["auth", "keys", "revoke", "--reason", "x"])
    assert result.exit_code != 0
    assert "--key-id" in _ESCAPES.sub("", result.output)


def test_unexpected_errors_are_reported_without_their_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unexpected exception is an internal error whose text, which may hold secrets, is dropped."""
    monkeypatch.setattr(
        api_key_operations,
        "list_keys",
        AsyncMock(side_effect=RuntimeError("postgresql://user:hunter2@db/x")),
    )

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    assert result.exit_code == 1
    assert _error(result)["code"] == "internal_error"
    assert "hunter2" not in result.stderr


def test_secret_file_is_created_exclusively(tmp_path: Path) -> None:
    """The secret file is owner-only and never overwrites an existing file."""
    target = tmp_path / "k.key"
    auth_keys.write_secret_file(target, "secret")

    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    with pytest.raises(FileExistsError):
        auth_keys.write_secret_file(target, "again")


def test_an_absurd_duration_is_a_usage_error_not_a_traceback() -> None:
    """A duration too large for ``timedelta`` is the same usage error as any malformed one."""
    with pytest.raises(Exception, match="d, h or m"):
        auth_keys.parse_duration("99999999999d")


def test_settings_failures_use_the_common_error_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invalid settings are an internal error that does not echo the settings' values."""
    from harborrag_runtime.config import settings as settings_module

    def broken(*args: object, **kwargs: object) -> NoReturn:
        raise ValueError("HARBORRAG_CONTROL_DB_URL=postgresql://u:hunter2@db/x is invalid")

    monkeypatch.setattr(settings_module, "RuntimeSettings", broken)

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    assert result.exit_code == 1
    assert _error(result)["code"] == "internal_error"
    assert "hunter2" not in result.output


def test_the_default_secret_output_gets_a_private_key_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``~/.harborrag/keys`` is created owner-only when it is missing."""
    monkeypatch.setenv("HOME", str(tmp_path))

    destination = auth_keys.default_secret_output("demo-laptop")
    auth_keys.check_secret_output(destination)

    key_dir = tmp_path / ".harborrag" / "keys"
    assert destination == key_dir / "demo-laptop.key"
    assert stat.S_IMODE(key_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(key_dir.parent.stat().st_mode) == 0o700
    assert not destination.exists()


def test_a_missing_secret_output_directory_is_created_private(tmp_path: Path) -> None:
    """Each missing directory above a chosen secret file is created owner-only."""
    destination = tmp_path / "private" / "nested" / "demo-laptop.key"

    auth_keys.check_secret_output(destination)

    assert stat.S_IMODE(destination.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(destination.parent.parent.stat().st_mode) == 0o700
    assert not destination.exists()


def test_missing_schema_is_reported_with_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing key table is ``not_ready`` and says how to apply the migrations."""
    from harborrag_runtime.security.api_key_operations import ApiKeySchemaMissing

    missing = ApiKeySchemaMissing(remedy=api_key_operations.UPGRADE_HINT)
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", AsyncMock(side_effect=missing))

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    assert result.exit_code == 6
    error = _error(result)
    assert error["code"] == "not_ready"
    assert error["message"] == str(missing)
    assert "start the API once" in error["message"]


@pytest.mark.parametrize(
    "argv",
    [
        ["auth", "keys", "list", "--tenant", "t"],
        ["auth", "keys", "revoke", "--key-id", "0" * 24, "--reason", "lost"],
        ["auth", "keys", "revoke", "--tenant", "t", "--owner", "user-demo", "--reason", "left"],
    ],
    ids=["list", "revoke-key", "revoke-owner"],
)
def test_list_and_revoke_need_only_the_key_move(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    """``list`` and ``revoke`` ask for ``KEYS_MOVED``, whose refusal never names ``--migrate``.

    Mutant killed: ``list`` or ``revoke`` asking for ``HEAD``, whose refusal tells the
    operator to re-run with ``--migrate``, an option these commands do not have.
    """
    ensure = AsyncMock(return_value=False)
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", ensure)
    monkeypatch.setattr(api_key_operations, "list_keys", AsyncMock(return_value=[]))
    monkeypatch.setattr(api_key_operations, "revoke_key", AsyncMock(return_value="revoked"))
    monkeypatch.setattr(api_key_operations, "revoke_owner", AsyncMock(return_value=[]))

    result = CliRunner().invoke(app, argv)

    assert result.exit_code == 0, result.stderr
    assert ensure.call_args.kwargs == {
        "migrate": False,
        "need": api_key_operations.KeySchemaNeed.KEYS_MOVED,
    }
    assert "--migrate" not in api_key_operations.KeySchemaNeed.KEYS_MOVED.remedy


def test_settings_come_from_the_checkout_unless_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkout supplies the database URL and environment unless they are exported."""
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


def test_a_missing_dsn_variable_refuses_to_start(monkeypatch):
    monkeypatch.delenv(auth_keys.MANAGEMENT_DSN_FILE_ENV)
    listing = AsyncMock(return_value=[])
    monkeypatch.setattr(api_key_operations, "list_keys", listing)

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    assert auth_keys.MANAGEMENT_DSN_FILE_ENV in _error(result)["message"]
    listing.assert_not_called()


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
    """A local SQLite database, which no MCP server reads, is warned about."""
    monkeypatch.setattr(api_key_operations, "list_keys", AsyncMock(return_value=[]))

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    assert result.exit_code == 0, result.stderr
    assert "names a local SQLite database" in caplog.text
    assert auth_keys.MANAGEMENT_DSN_FILE_ENV in caplog.text
    assert ":memory:" not in caplog.text  # the DSN itself is never logged
    assert json.loads(result.stdout) == {"keys": []}


def test_the_sqlite_hint_reaches_stderr_when_the_command_fails(
    cli_project: Path,
    _management_dsn: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The SQLite warning prints at once, so a failure on the wrong database carries it."""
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


def test_constraint_rejection_is_explained_without_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejected row is ``invalid_state`` with the fix, never the bound values."""
    from sqlalchemy.exc import IntegrityError

    from harborrag_runtime.security.api_key_operations import ApiKeyRejected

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


def test_unstamped_schema_is_reported_with_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key table without a migration stamp is ``not_ready`` and names the fix."""
    from harborrag_runtime.security.api_key_operations import ApiKeySchemaUnstamped

    monkeypatch.setattr(
        api_key_operations,
        "ensure_key_schema",
        AsyncMock(side_effect=ApiKeySchemaUnstamped("sqlite:///x")),
    )

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    error = _error(result)
    assert result.exit_code == 6
    assert error["code"] == "not_ready"
    assert "no migration stamp" in error["message"] and "alembic" in error["message"]


def test_schema_behind_head_is_reported_with_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    """A database behind the release is ``not_ready`` and names both revisions."""
    from harborrag_runtime.security.api_key_operations import ApiKeySchemaBehind

    behind = ApiKeySchemaBehind(
        "sqlite:///x", "0054", "0055", remedy=api_key_operations.UPGRADE_HINT
    )
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", AsyncMock(side_effect=behind))

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t"])

    error = _error(result)
    assert result.exit_code == 6
    assert error["code"] == "not_ready"
    assert "0054" in error["message"] and "start the API once" in error["message"]


def test_an_unavailable_key_store_is_named_without_its_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store outage is ``dependency_unavailable`` with the adapter's own message."""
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


def test_revoking_an_unknown_key_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key ID with no key is ``not_found``."""
    monkeypatch.setattr(api_key_operations, "revoke_key", AsyncMock(return_value="not_found"))

    result = CliRunner().invoke(
        app, ["auth", "keys", "revoke", "--key-id", "f" * 24, "--reason", "lost"]
    )

    assert result.exit_code == 3
    assert _error(result)["code"] == "not_found"


def test_revoke_by_owner_with_only_expired_keys_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """An owner with no active key gets an empty list, not an error."""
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
    """A rule the DSN breaks names the DSN file, never the value.

    It does not name ``HARBORRAG_CONTROL_DB_URL`` either, because the file overrides it.
    """
    monkeypatch.setenv("HARBORRAG_ENV", "staging")
    _management_dsn.write_text("sqlite+aiosqlite:///hunter2.db\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    message = _error(result)["message"]
    assert auth_keys.MANAGEMENT_DSN_FILE_ENV in message and "SQLite" in message
    assert "HARBORRAG_CONTROL_DB_URL" not in message
    assert "hunter2" not in result.output


@pytest.mark.acl
def test_operator_settings_refuse_a_removed_access_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The operator commands' settings refuse a removed access variable before any key read.

    ``auth bootstrap``, ``auth keys`` and ``labels backfill`` share these settings, and
    ``auth bootstrap`` may migrate. The envelope names the variable, not its value.

    Kills: the operator commands' settings built without the start-up guard.
    """
    listing = AsyncMock(return_value=[])
    monkeypatch.setattr(api_key_operations, "list_keys", listing)
    monkeypatch.setenv("HARBORRAG_CORPUS_SHARED_TENANT_ID", "leak-7f3a")

    result = CliRunner().invoke(
        app, ["auth", "keys", "list", "--tenant", "engineering", "-o", "json"]
    )

    assert result.exit_code == 1, result.output
    error = _error(result)
    assert error["code"] == "internal_error"
    assert "HARBORRAG_CORPUS_SHARED_TENANT_ID was removed in 2.1.0" in error["message"]
    assert "leak-7f3a" not in result.output
    listing.assert_not_awaited()
    api_key_operations.ensure_key_schema.assert_not_awaited()
    assert list(tmp_path.rglob("*.db")) == []


def test_a_settings_error_the_dsn_did_not_cause_keeps_its_own_detail(monkeypatch):
    monkeypatch.setenv("HARBORRAG_ENV", "qa")

    result = CliRunner().invoke(app, ["auth", "keys", "list", "--tenant", "t", "-o", "json"])

    assert result.exit_code == 1
    message = _error(result)["message"]
    assert "env" in message and auth_keys.MANAGEMENT_DSN_FILE_ENV not in message


def test_list_honours_the_output_option(monkeypatch: pytest.MonkeyPatch) -> None:
    """``list`` prints YAML or a table on request."""
    rows = [{"key_id": "0" * 24, "name": "laptop", "owner": "user-demo", "state": "active"}]
    monkeypatch.setattr(api_key_operations, "list_keys", AsyncMock(return_value=rows))

    as_yaml = CliRunner().invoke(app, ["auth", "keys", "list", "-o", "yaml"])
    as_table = CliRunner().invoke(app, ["auth", "keys", "list", "-o", "table"])

    assert as_yaml.exit_code == 0 and as_table.exit_code == 0
    assert "keys:" in as_yaml.stdout and "key_id" in as_yaml.stdout
    assert "laptop" in as_table.stdout and not as_table.stdout.lstrip().startswith("{")


def test_list_defaults_the_tenant_like_the_resource_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``list`` takes the default tenant, then ``HARBORRAG_TENANT_ID``."""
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
