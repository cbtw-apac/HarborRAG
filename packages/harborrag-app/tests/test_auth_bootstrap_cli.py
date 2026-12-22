"""``harborrag auth bootstrap-admin`` creates a tenant's first admin and hands over one secret file."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import shutil
import sqlite3
import stat
import traceback
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from click.testing import Result
from typer.testing import CliRunner

from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
    SqlAccessAdminStore,
)
from harborrag_app.cli.commands import auth_bootstrap, auth_keys
from harborrag_app.cli.main import app, main
from harborrag_core.contracts.errors import (
    HarborAlreadyExistsError,
    HarborAuthorizationUnavailableError,
    HarborValidationError,
)
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.api_keys import parse_key
from harborrag_core.security.context import PLATFORM_TENANT_ID
from harborrag_engine.security import BootstrapRequest
from harborrag_runtime.composition import access
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.security import access_operations, api_key_operations

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "CANARY-TENANT-A"
CLI_BOUNDARY_LOGGER = "harborrag.app.cli.invoke"
ACL_TABLES = (
    "tenants",
    "acl_users",
    "acl_groups",
    "acl_group_memberships",
    "acl_grants",
    "acl_api_keys",
    "acl_audit_log",
)
PRINTED_FIELDS = {
    "tenant_id",
    "user_id",
    "group_id",
    "grant_id",
    "key_id",
    "environment",
    "expires_at",
    "secret_written_to",
}


@pytest.fixture(autouse=True)
def _no_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("harborrag_app.cli.project.find_legacy_checkout", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _management_dsn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Name the test's control database in the DSN file every command refuses to start without."""
    dsn_file = tmp_path / "management.dsn"
    dsn_file.write_text(os.environ["HARBORRAG_CONTROL_DB_URL"], encoding="utf-8")
    dsn_file.chmod(0o600)
    monkeypatch.setenv(auth_keys.MANAGEMENT_DSN_FILE_ENV, str(dsn_file))


@pytest.fixture
def database(tmp_path: Path, acl_sqlite_template: Path) -> Path:
    """The migrated control database ``HARBORRAG_CONTROL_DB_URL`` already points at."""
    return shutil.copyfile(acl_sqlite_template, tmp_path / "control.db")


def _row_counts(database: Path) -> dict[str, int]:
    with sqlite3.connect(database) as connection:
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
            for table in ACL_TABLES
        }


def _bootstrap(output: Path | None, *extra: str, email: str = "Admin.User@Example.com"):
    arguments = ["auth", "bootstrap-admin", "--tenant", TENANT, "--email", email]
    arguments += ["--name", "Admin User", "--expires-in", "1d", *extra]
    if output is not None:
        arguments += ["--secret-output", str(output)]
    return CliRunner().invoke(app, arguments)


def _reissue(output: Path, *extra: str, email: str = "Admin.User@Example.com"):
    arguments = ["auth", "bootstrap-admin", "--reissue", "--tenant", TENANT, "--email", email]
    arguments += ["--expires-in", "1d", "--secret-output", str(output), "-o", "json", *extra]
    return CliRunner().invoke(app, arguments)


def _error(result) -> dict:
    return json.loads(result.stderr)["error"]


def _audit_actions(database: Path) -> list[tuple[str, str]]:
    with sqlite3.connect(database) as connection:
        return list(connection.execute("SELECT action, actor FROM acl_audit_log ORDER BY audit_id"))


@pytest.mark.parametrize(
    "tenant",
    ["", " CANARY-TENANT-A", "CANARY-TENANT-A ", "*", PLATFORM_TENANT_ID, "T" * 129],
    ids=["blank", "leading-space", "trailing-space", "all-tenants", "platform", "129-chars"],
)
def test_malformed_tenant_is_refused_before_any_file_or_row(
    database: Path, tmp_path: Path, tenant: str
) -> None:
    """A malformed tenant bootstraps no second admin beside the real tenant's.

    The real tenant is bootstrapped first, so a padded one would be a second admin whose
    tenant prints as ``CANARY-TENANT-A``. A padded, ``*`` or over-long tenant is refused by the
    CLI's own tenant check, before the command runs. A blank one reaches the command,
    because the CLI counts an empty ``--tenant`` as unset and checks the tenant it falls
    back to.

    Mutants killed, by the blank case: the command's early tenant check removed, so the
    secret file's directory is created for a refused request; and that check removed
    together with the engine's, so the run exits 0.
    """
    assert _bootstrap(tmp_path / "first.key", "-o", "json").exit_code == 0
    before = _row_counts(database)
    output = tmp_path / "refused" / "admin.key"
    arguments = ["auth", "bootstrap-admin", "--tenant", tenant, "--email", "other@example.com"]
    arguments += ["--name", "Other", "--expires-in", "1d", "--secret-output", str(output)]

    result = CliRunner().invoke(app, [*arguments, "-o", "json"])

    assert result.exit_code == 2
    error = _error(result)
    assert error["code"] == "validation_error"
    assert [item["field"] for item in error["details"]] == ["tenant_id"]
    assert not output.parent.exists()
    assert _row_counts(database) == before


def test_bad_key_name_is_refused_before_any_directory_is_created(
    database: Path, tmp_path: Path
) -> None:
    """Mutant killed: the key name checked only after the destination's directories exist."""
    output = tmp_path / "refused" / "admin.key"

    result = _bootstrap(output, "--key-name", "../escape", "-o", "json")

    assert result.exit_code == 2
    assert [item["field"] for item in _error(result)["details"]] == ["key_name"]
    assert not output.parent.exists()


def test_missing_dsn_file_is_refused_before_any_directory_is_created(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutant killed: the DSN file read only after the destination's directories exist."""
    monkeypatch.delenv(auth_keys.MANAGEMENT_DSN_FILE_ENV)
    output = tmp_path / "refused" / "admin.key"
    before = _row_counts(database)

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == 1
    assert auth_keys.MANAGEMENT_DSN_FILE_ENV in _error(result)["message"]
    assert not output.parent.exists()
    assert _row_counts(database) == before


@pytest.mark.parametrize("tenant", ["", f"{TENANT}\n"])
def test_revoke_owner_refuses_an_invalid_explicit_tenant(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tenant: str
) -> None:
    """An empty explicit tenant must never redirect a bulk revocation to the default."""
    output = tmp_path / "first.key"
    bootstrap = _bootstrap(output, "-o", "json")
    assert bootstrap.exit_code == 0
    owner = "user:" + json.loads(bootstrap.stdout)["user_id"]
    monkeypatch.setenv("HARBORRAG_TENANT_ID", TENANT)
    result = CliRunner().invoke(
        app, ["auth", "keys", "revoke", "--tenant", tenant, "--owner", owner, "--reason", "lost"]
    )

    assert result.exit_code == 2
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT revoked_at FROM acl_api_keys").fetchall() == [(None,)]


def test_revoke_by_id_ignores_an_invalid_default_tenant(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad default must not prevent an operator revoking a lost key by ID."""
    output = tmp_path / "first.key"
    assert _bootstrap(output, "-o", "json").exit_code == 0
    key_id = _written_key_id(output)
    monkeypatch.setenv("HARBORRAG_TENANT_ID", "invalid\n")

    result = CliRunner().invoke(
        app, ["auth", "keys", "revoke", "--key-id", key_id, "--reason", "lost"]
    )

    assert result.exit_code == 0, result.stderr
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT revoked_at FROM acl_api_keys WHERE key_id = ?", (key_id,)
        ).fetchone()
    assert row is not None and row[0] is not None


def test_reissue_gives_the_existing_admin_a_new_key_after_its_key_was_revoked(
    database: Path, tmp_path: Path
) -> None:
    """A tenant whose only admin key was revoked recovers without SQL.

    Mutants killed: ``--reissue`` ignored, so the run is a second bootstrap and exits 4;
    the raw key printed; and the recovery audited as anyone but the operator.
    """
    first = tmp_path / "first.key"
    assert _bootstrap(first, "-o", "json").exit_code == 0
    revoked = CliRunner().invoke(
        app,
        ["auth", "keys", "revoke", "--key-id", _written_key_id(first), "--reason", "lost"],
    )
    assert revoked.exit_code == 0, revoked.stderr
    output = tmp_path / "recovered.key"

    result = _reissue(output, "--key-name", "recovered")

    assert result.exit_code == 0, result.stderr
    assert "hrk_" not in result.stdout
    assert "hrk_" not in result.stderr
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    printed = json.loads(result.stdout)
    assert printed["key_id"] == _written_key_id(output)
    assert set(printed) == PRINTED_FIELDS - {"group_id", "grant_id"}
    counts = _row_counts(database)
    assert (counts["acl_users"], counts["acl_api_keys"]) == (1, 2)
    action, actor = _audit_actions(database)[-1]
    assert (action, actor.startswith("system:bootstrap:")) == ("key.issued", True)


def test_reissue_for_an_email_that_names_no_admin_is_not_found_and_writes_nothing(
    database: Path, tmp_path: Path
) -> None:
    """Mutant killed: the not-found refusal reported as another failure, or after delivery."""
    assert _bootstrap(tmp_path / "first.key", "-o", "json").exit_code == 0
    before = _row_counts(database)
    output = tmp_path / "recovered.key"

    result = _reissue(output, email="nobody@example.com")

    assert result.exit_code == 3
    assert _error(result)["code"] == "not_found"
    assert not output.exists()
    assert _row_counts(database) == before


@pytest.mark.parametrize(
    "extra",
    [("--name", "Admin User"), ("--group-name", "ops-admins")],
    ids=["name", "group-name"],
)
def test_reissue_refuses_the_options_that_set_up_a_new_admin(
    database: Path, tmp_path: Path, extra: tuple[str, str]
) -> None:
    """Mutant killed: ``--name`` or ``--group-name`` silently ignored by ``--reissue``."""
    before = _row_counts(database)

    result = _reissue(tmp_path / "recovered.key", *extra)

    assert result.exit_code == 2
    assert "--reissue" in result.stderr
    assert _row_counts(database) == before


def test_bootstrap_without_reissue_requires_a_name(database: Path, tmp_path: Path) -> None:
    """Mutant killed: the ``--name`` requirement removed, so the refusal names no option."""
    arguments = ["auth", "bootstrap-admin", "--tenant", TENANT, "--email", "a@example.com"]
    arguments += ["--expires-in", "1d", "--secret-output", str(tmp_path / "admin.key")]

    result = CliRunner().invoke(app, arguments)

    assert result.exit_code == 2
    assert "--name" in result.stderr


@pytest.mark.parametrize("output_format", ["json", "table", "yaml"])
def test_bootstrap_writes_secret_to_private_file_and_prints_only_ids(
    database: Path, tmp_path: Path, output_format: str
) -> None:
    """Mutant killed: the raw key is printed, or the file is created world-readable."""
    output = tmp_path / "admin.key"

    result = _bootstrap(output, "--migrate", "-o", output_format)

    assert result.exit_code == 0, result.stderr
    assert "hrk_" not in result.stdout
    assert "hrk_" not in result.stderr
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert parse_key(output.read_text(encoding="ascii").strip()) is not None
    if output_format == "json":
        assert set(json.loads(result.stdout)) == PRINTED_FIELDS
    assert _row_counts(database)["acl_api_keys"] == 1


def test_bootstrap_refuses_existing_output_file_before_touching_store(
    database: Path, tmp_path: Path
) -> None:
    """Mutant killed: the store is written before the output path is checked."""
    output = tmp_path / "admin.key"
    output.write_text("keep me\n", encoding="ascii")
    before = _row_counts(database)

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == 2
    assert _row_counts(database) == before
    assert output.read_text(encoding="ascii") == "keep me\n"


def test_second_bootstrap_for_tenant_is_refused_and_writes_nothing(
    database: Path, tmp_path: Path
) -> None:
    """Mutant killed: a refused second bootstrap is reported as success."""
    assert _bootstrap(tmp_path / "first.key", "-o", "json").exit_code == 0
    before = _row_counts(database)
    second = tmp_path / "second.key"

    result = _bootstrap(second, "-o", "json", email="other@example.com")

    assert result.exit_code == 4
    assert _error(result)["code"] == "already_exists"
    assert _row_counts(database) == before
    assert not second.exists()


def test_bootstrap_requires_explicit_tenant(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutant killed: the tenant falls back to HARBORRAG_TENANT_ID."""
    monkeypatch.setenv("HARBORRAG_TENANT_ID", TENANT)
    before = _row_counts(database)

    result = CliRunner().invoke(
        app,
        [
            "auth",
            "bootstrap-admin",
            "--email",
            "a@example.com",
            "--name",
            "Admin",
            "--expires-in",
            "1d",
        ]
        + ["--secret-output", str(tmp_path / "admin.key")],
    )

    assert result.exit_code == 2
    assert "--tenant" in result.stderr
    assert _row_counts(database) == before


def test_group_name_option_reaches_the_service(database: Path, tmp_path: Path) -> None:
    """Mutant killed: --group-name is ignored and the default group is created."""
    result = _bootstrap(tmp_path / "admin.key", "--group-name", "ops-admins", "-o", "json")

    assert result.exit_code == 0, result.stderr
    with sqlite3.connect(database) as connection:
        names = [row[0] for row in connection.execute("SELECT name FROM acl_groups")]
    assert names == ["ops-admins"]


def test_invalid_email_is_a_validation_error_and_writes_nothing(
    database: Path, tmp_path: Path
) -> None:
    """Mutant killed: a rejected request is reported as an internal error."""
    output = tmp_path / "admin.key"
    before = _row_counts(database)

    result = _bootstrap(output, "-o", "json", email="not-an-email")

    assert result.exit_code == 2
    assert _error(result)["code"] == "validation_error"
    assert _row_counts(database) == before
    assert not output.exists()


def _fail_with(monkeypatch: pytest.MonkeyPatch, failure: BaseException) -> None:
    def refuse(path: Path, secret: str) -> None:
        raise failure

    monkeypatch.setattr(auth_bootstrap, "write_secret_file", refuse)


def test_migrate_flag_reaches_the_schema_check_before_the_bootstrap(
    database: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mutant killed: ``--migrate`` is not passed on, or the check runs after the bootstrap."""
    calls: list[str] = []
    bootstrap = access_operations.bootstrap_admin

    async def ensure(*args: object, **kwargs: object) -> bool:
        calls.append("ensure")
        return True

    async def recorded(*args, **kwargs):
        calls.append("bootstrap")
        return await bootstrap(*args, **kwargs)

    ensure_mock = AsyncMock(side_effect=ensure)
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", ensure_mock)
    monkeypatch.setattr(access_operations, "bootstrap_admin", recorded)

    result = _bootstrap(tmp_path / "admin.key", "--migrate", "-o", "json")

    assert result.exit_code == 0, result.stderr
    assert calls == ["ensure", "bootstrap"]
    assert ensure_mock.call_args.kwargs == {"migrate": True}
    assert "applied the pending control-plane migrations" in caplog.text


def test_failed_bootstrap_after_migrating_leaves_stderr_as_the_error_envelope(
    cli_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The whole command, with the CLI's own log handler, prints nothing but the envelope.

    The settings are stubbed, because the SQLite warning of real ones releases the held
    notices. Mutant killed: the held migration notice released although the command failed.
    """
    monkeypatch.chdir(cli_project)
    monkeypatch.delenv("HARBORRAG_LOG_LEVEL", raising=False)
    monkeypatch.setattr(logging.getLogger("harborrag"), "handlers", [])
    settings = RuntimeSettings(control_db_url="postgresql+asyncpg://u:p@localhost/d", env="dev")
    monkeypatch.setattr(auth_bootstrap, "runtime_settings", lambda: settings)
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", AsyncMock(return_value=True))
    refusal = AsyncMock(side_effect=HarborAlreadyExistsError("taken", existing_id="x"))
    monkeypatch.setattr(access_operations, "bootstrap_admin", refusal)
    arguments = ["auth", "bootstrap-admin", "--tenant", TENANT, "--email", "a@example.com"]
    arguments += ["--name", "Admin", "--expires-in", "1d", "--migrate", "-o", "json"]
    capsys.readouterr()

    code = main([*arguments, "--secret-output", str(tmp_path / "admin.key")])

    assert code == 4
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "already_exists"


@pytest.mark.parametrize("command", [_bootstrap, _reissue], ids=["bootstrap", "reissue"])
@pytest.mark.parametrize(
    ("field", "extra"),
    [
        ("email", ("--email", "not-an-email")),
        ("lifetime", ("--expires-in", "8d")),
        ("lifetime", ("--expires-in", "59m")),
    ],
    ids=["email", "lifetime-too-long", "lifetime-too-short"],
)
def test_a_request_the_service_would_refuse_is_refused_before_migrating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: Callable[..., Result],
    field: str,
    extra: tuple[str, ...],
) -> None:
    """A typo in an option neither migrates the control database nor creates a directory.

    Mutant killed: the request checked only by the service, after ``--migrate`` ran.
    """
    ensure = AsyncMock(return_value=True)
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", ensure)
    output = tmp_path / "refused" / "admin.key"

    result = command(output, "--migrate", "-o", "json", *extra)

    assert result.exit_code == 2
    assert [item["field"] for item in _error(result)["details"]] == [field]
    ensure.assert_not_awaited()
    assert not output.parent.exists()


@pytest.mark.parametrize(
    ("option", "field"), [("--name", "display_name"), ("--group-name", "group_name")]
)
def test_a_blank_name_is_refused_before_migrating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, field: str
) -> None:
    """Mutant killed: the two names that only a bootstrap takes left out of the early check."""
    ensure = AsyncMock(return_value=True)
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", ensure)

    result = _bootstrap(tmp_path / "admin.key", "--migrate", "-o", "json", option, " ")

    assert result.exit_code == 2
    assert [item["field"] for item in _error(result)["details"]] == [field]
    ensure.assert_not_awaited()


@pytest.mark.parametrize("named", [True, False], ids=["named", "defaulted"])
def test_the_keys_environment_is_printed_and_a_defaulted_one_is_pointed_out(
    database: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    named: bool,
) -> None:
    """A production server refuses a ``dev`` key, so a forgotten variable must show.

    Mutants killed: the environment not printed, and the notice missing or given always.
    """
    if named:
        monkeypatch.setenv("HARBORRAG_ENV", "dev")
    else:
        monkeypatch.delenv("HARBORRAG_ENV", raising=False)

    output = tmp_path / "admin.key"

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == 0, result.stderr
    environment = json.loads(result.stdout)["environment"]
    assert output.read_text(encoding="ascii").startswith(f"hrk_{environment}_v1_")
    assert ("HARBORRAG_ENV is not set" in caplog.text) is not named


def test_dangling_symlink_output_is_refused_before_touching_store(
    database: Path, tmp_path: Path
) -> None:
    """Mutant killed: the check follows the symlink and sees no file."""
    output = tmp_path / "admin.key"
    output.symlink_to(tmp_path / "elsewhere.key")
    before = _row_counts(database)

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == 2
    assert _row_counts(database) == before
    assert not (tmp_path / "elsewhere.key").exists()


def test_partial_file_is_removed_after_a_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutant killed: a half-written secret file stays and blocks the retry."""

    class _Full:
        def __init__(self, descriptor: int) -> None:
            self.descriptor = descriptor

        def __enter__(self) -> _Full:
            return self

        def __exit__(self, *exc: object) -> None:
            os.close(self.descriptor)

        def write(self, text: str) -> None:
            raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr(os, "fdopen", lambda descriptor, *a, **k: _Full(descriptor))
    output = tmp_path / "admin.key"

    with pytest.raises(OSError, match="no space"):
        auth_keys.write_secret_file(output, "hrk_x")

    assert not output.exists()


def test_secret_file_and_its_directory_are_synced_before_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The secret is on disk, and so is its directory entry, before the key is committed.

    Mutants killed: the file's ``fsync`` removed, and the directory's ``fsync`` removed;
    either lets a power loss just after the commit leave an admin whose secret is gone.
    """
    synced: list[tuple[int, bool]] = []
    real_fsync = os.fsync

    def record(descriptor: int) -> None:
        info = os.fstat(descriptor)
        synced.append((info.st_ino, stat.S_ISDIR(info.st_mode)))
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", record)
    output = tmp_path / "admin.key"

    auth_keys.write_secret_file(output, "hrk_x")

    assert synced == [(output.stat().st_ino, False), (tmp_path.stat().st_ino, True)]


def test_a_failed_directory_sync_removes_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delivery that fails on the directory sync leaves no file, as nothing is committed.

    Mutant killed: the directory synced outside the cleanup, which leaves the secret of a
    key that is never committed.
    """
    real_fsync = os.fsync

    def refuse_directories(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError(errno.EIO, "sync failed")
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", refuse_directories)
    output = tmp_path / "admin.key"

    with pytest.raises(OSError, match="sync failed"):
        auth_keys.write_secret_file(output, "hrk_x")

    assert not output.exists()


def test_each_directory_the_command_creates_is_synced_into_its_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a new machine the secret's whole path survives a power loss, not only its last part.

    Mutant killed: only the secret's own directory synced, so ``~/.harborrag`` can vanish
    with the one copy of a committed key's secret.
    """
    synced: list[int] = []
    real_fsync = os.fsync

    def record(descriptor: int) -> None:
        synced.append(os.fstat(descriptor).st_ino)
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", record)

    auth_keys.check_secret_output(tmp_path / ".harborrag" / "keys" / "admin.key")

    assert synced == [tmp_path.stat().st_ino, (tmp_path / ".harborrag").stat().st_ino]


def test_a_platform_that_cannot_open_a_directory_still_gets_its_secret_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses to open a directory, so its sync is skipped there.

    Mutant killed: the directory synced on every platform, so no bootstrap can deliver.
    """
    real_open = os.open

    def refuse_directories(path: Path, flags: int, mode: int = 0o777) -> int:
        if Path(path).is_dir():
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_open(path, flags, mode)

    monkeypatch.delattr(os, "O_DIRECTORY")
    monkeypatch.setattr(os, "open", refuse_directories)
    output = tmp_path / "admin.key"

    auth_keys.write_secret_file(output, "hrk_x")

    assert output.read_text(encoding="ascii") == "hrk_x\n"


def test_a_file_this_run_did_not_create_is_never_removed(tmp_path: Path) -> None:
    """Mutant killed: cleanup runs for an O_EXCL collision and deletes someone else's file."""
    output = tmp_path / "admin.key"
    output.write_text("keep me\n", encoding="ascii")

    with pytest.raises(FileExistsError):
        auth_keys.write_secret_file(output, "hrk_x")

    assert output.read_text(encoding="ascii") == "keep me\n"


def _refuse_commit(monkeypatch: pytest.MonkeyPatch, failure: BaseException) -> None:
    async def refuse(*args: object, **kwargs: object) -> bool:
        raise failure

    monkeypatch.setattr(SqlAccessAdminStore, "apply", refuse)


def test_failed_secret_write_leaves_no_rows_and_a_retry_succeeds(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutant killed: ``bootstrap_admin`` commits before it delivers, stranding the tenant."""
    _fail_with(monkeypatch, OSError("disk full"))
    output = tmp_path / "admin.key"
    before = _row_counts(database)

    failed = _bootstrap(output, "-o", "json")
    monkeypatch.setattr(auth_bootstrap, "write_secret_file", auth_keys.write_secret_file)
    retried = _bootstrap(output, "-o", "json")

    assert failed.exit_code == 1
    assert _error(failed)["code"] == "internal_error"
    assert "hrk_" not in failed.stderr
    assert retried.exit_code == 0, retried.stderr
    assert _row_counts(database)["acl_api_keys"] == before["acl_api_keys"] + 1


@pytest.mark.parametrize(
    ("refusal", "exit_code"),
    [
        (HarborAlreadyExistsError("taken", existing_id="x"), 4),
        (HarborValidationError("bad"), 2),
    ],
    ids=["already_exists", "validation"],
)
def test_commit_definitively_refused_after_the_file_was_written_removes_the_file(
    database: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Exception,
    exit_code: int,
) -> None:
    """Mutant killed: the secret file of a key the store refused stays behind."""
    _refuse_commit(monkeypatch, refusal)
    output = tmp_path / "admin.key"
    before = _row_counts(database)

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == exit_code
    assert not output.exists()
    assert _row_counts(database) == before
    assert "hrk_" not in result.stderr


def _logged_traceback(caplog: pytest.LogCaptureFixture) -> str:
    """Return the traceback the CLI's error boundary logged, not what a driver logged."""
    (failure,) = [record for record in caplog.records if record.name == CLI_BOUNDARY_LOGGER]
    assert failure.exc_info is not None
    return "".join(traceback.format_exception(failure.exc_info[1]))


def test_a_store_failure_before_the_commit_removes_the_file_and_is_unavailable(
    database: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A login that may not write, or a lock that timed out, leaves nothing to check by hand.

    Mutants killed: the failure reported as an unknown outcome, which keeps the secret of
    a key that never existed and tells the operator to look for it; and its cause lost.
    """
    caplog.set_level(logging.DEBUG, logger=CLI_BOUNDARY_LOGGER)
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TABLE acl_audit_log")
    output = tmp_path / "admin.key"

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == 6, result.stderr
    assert _error(result)["code"] == "dependency_unavailable"
    assert "nothing was created" in _error(result)["message"]
    assert not output.exists()
    assert "no such table: acl_audit_log" in _logged_traceback(caplog)
    assert "hrk_" not in _logged_traceback(caplog) + result.stderr


def _written_key_id(output: Path) -> str:
    parsed = parse_key(output.read_text(encoding="ascii").strip())
    assert parsed is not None
    return parsed.key_id


@pytest.mark.parametrize(
    "failure",
    [HarborAuthorizationUnavailableError("down"), ConnectionResetError("reset")],
    ids=["store_unavailable", "connection_lost"],
)
def test_unknown_commit_outcome_keeps_the_file_and_names_the_key_and_the_check(
    database: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
) -> None:
    """Keep the key file and log the cause when the commit may have succeeded."""
    caplog.set_level(logging.DEBUG, logger=CLI_BOUNDARY_LOGGER)
    _refuse_commit(monkeypatch, failure)
    output = tmp_path / "admin.key"

    result = _bootstrap(output, "-o", "json")

    error = _error(result)
    key_id = _written_key_id(output)
    assert result.exit_code == 1
    assert error["details"] == {"key_id": key_id, "secret_written_to": str(output)}
    assert "unknown" in error["message"]
    assert f"harborrag auth keys list --tenant {TENANT}" in error["message"]
    assert "may still be finishing" in error["message"]
    assert "new --secret-output" in error["message"]
    assert "delete the file and" not in error["message"]
    assert f"{type(failure).__name__}: {failure}" in _logged_traceback(caplog)
    assert "hrk_" not in _logged_traceback(caplog) + result.stderr


def test_interrupt_during_the_commit_keeps_the_file_and_logs_the_key_id(
    database: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mutant killed: Ctrl-C during the commit removes the file of a possibly valid key."""
    _refuse_commit(monkeypatch, KeyboardInterrupt())
    output = tmp_path / "admin.key"

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == 130
    assert _written_key_id(output) in caplog.text
    assert "hrk_" not in caplog.text


def test_a_store_that_does_not_close_leaves_a_created_admin_reported_as_created(
    database: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The command prints the new admin and exits 0, and warns by error type only.

    Kills: the close error reported as an unknown outcome, so the operator goes looking for
    a key that is live; the warning dropped with the logs of a failed command.
    """
    close = access.AccessAdminResources.aclose

    async def close_then_fail(resources: access.AccessAdminResources) -> None:
        await close(resources)
        raise OSError("pool said no at synthetic-host")

    monkeypatch.setattr(access.AccessAdminResources, "aclose", close_then_fail)
    output = tmp_path / "admin.key"

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["key_id"] == _written_key_id(output)
    [warning] = [r for r in caplog.records if r.name == access_operations.logger.name]
    assert (warning.levelname, warning.error_type) == ("WARNING", "OSError")
    assert "synthetic-host" not in caplog.text + result.stderr


def test_cancellation_during_the_commit_keeps_the_file_and_is_re_raised(
    database: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mutant killed: cancellation during the commit removes the file of a possibly valid key."""
    _refuse_commit(monkeypatch, asyncio.CancelledError())
    output = tmp_path / "admin.key"
    request = BootstrapRequest(
        tenant_id=TenantId(TENANT),
        email="admin@example.com",
        display_name="Admin User",
        operator="op@host",
        key_name="admin",
        lifetime=timedelta(days=1),
    )

    settings = auth_keys.runtime_settings()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            auth_bootstrap._deliver_then_commit(
                lambda deliver: access_operations.bootstrap_admin(
                    settings, request, deliver=deliver
                ),
                output,
                request.tenant_id,
            )
        )

    assert _written_key_id(output) in caplog.text


def test_interrupt_after_the_commit_returned_keeps_the_file_and_the_rows(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutant killed: cleanup runs after the commit, leaving a valid key with no file."""
    from harborrag_app.cli import invoke

    def interrupted(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(invoke, "_print_result", interrupted)
    output = tmp_path / "admin.key"

    _bootstrap(output, "-o", "json")

    assert _row_counts(database)["acl_api_keys"] == 1
    assert _written_key_id(output)


def test_a_leftover_secret_file_is_refused_with_advice_on_removing_it(
    database: Path, tmp_path: Path
) -> None:
    """Mutant killed: the refusal gives no way out for a file left by a crashed bootstrap."""
    output = tmp_path / "admin.key"
    output.write_text("left over\n", encoding="ascii")

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == 2
    assert "remove it" in result.stderr
    assert "--secret-output" in result.stderr


def test_interrupt_during_delivery_leaves_no_rows_and_no_file(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutant killed: Ctrl-C during delivery leaves a partial secret file or rows."""
    _fail_with(monkeypatch, KeyboardInterrupt())
    output = tmp_path / "admin.key"
    before = _row_counts(database)

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == 130
    assert not output.exists()
    assert _row_counts(database) == before


@pytest.mark.parametrize("planted", ["file", "dangling_symlink"])
def test_output_appearing_after_the_check_writes_nothing_and_is_left_untouched(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planted: str
) -> None:
    """Mutant killed: O_EXCL is dropped, or cleanup removes a file this run did not create."""
    output = tmp_path / "admin.key"
    target = tmp_path / "elsewhere.key"

    async def plant(*args: object, **kwargs: object) -> bool:
        if planted == "file":
            output.write_text("keep me\n", encoding="ascii")
        else:
            output.symlink_to(target)
        return False

    monkeypatch.setattr(api_key_operations, "ensure_key_schema", plant)
    before = _row_counts(database)

    result = _bootstrap(output, "-o", "json")

    assert result.exit_code == 1
    assert _row_counts(database) == before
    assert not target.exists()
    if planted == "file":
        assert output.read_text(encoding="ascii") == "keep me\n"
    else:
        assert output.is_symlink()
