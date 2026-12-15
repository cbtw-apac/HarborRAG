"""Path arguments resolve from where the user ran the command, not the activated root.

`main()` moves into the project before Click parses argv, so without rebasing a relative
output path typed in a project subdirectory would be looked up at the project root.
Discovery also stops at the nearest marker, so a checkout is not outranked by a stray
`harborrag.yaml` in an ancestor.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from project_test_support import scaffold

from harborrag_app.cli import bodies
from harborrag_app.cli import main as cli
from harborrag_app.cli import project as project_module
from harborrag_app.cli.environment import checkout_write_refusal
from harborrag_core.schemas.ids import ApiKeyId, GrantId, GroupId, TenantId, UserId
from harborrag_core.security.access_admin import IssuedKey
from harborrag_core.security.grants import Caller, CallerKind
from harborrag_engine.security import BootstrapResult
from harborrag_runtime.security import access_operations, api_key_operations

pytestmark = pytest.mark.unit

_BOOTSTRAP = ["auth", "bootstrap-admin", "--tenant", "t", "--email", "admin@example.com",
              "--name", "Admin User", "--expires-in", "1d"]  # fmt: skip


@pytest.fixture
def in_project_subdirectory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stand in a subdirectory of a new project, with no project chosen by environment."""
    root = scaffold(tmp_path / "proj")
    sub = root / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)
    monkeypatch.delenv("HARBORRAG_PROJECT", raising=False)
    return sub.resolve()


def test_a_relative_secret_output_lands_where_the_user_stood_and_is_reported_absolute(
    in_project_subdirectory: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """A relative ``--secret-output`` is written under the directory the user ran from."""
    from harborrag_app.cli.commands import auth_bootstrap, auth_keys

    admin = Caller(CallerKind.USER, UserId("usr_admin"), TenantId("t"))
    created = BootstrapResult(
        user_id=UserId("usr_admin"),
        group_id=GroupId("grp_admins"),
        grant_id=GrantId("gnt_admin"),
        key=IssuedKey(
            key_id=ApiKeyId("0123456789abcdef01234567"),
            owner=admin,
            name="admin",
            expires_at=datetime(2026, 12, 1, tzinfo=UTC),
            raw_key="hrk_dev_v1_0123456789abcdef01234567." + "a" * 43,
        ),
    )
    dsn_file = in_project_subdirectory.parent / "management.dsn"
    dsn_file.write_text("sqlite+aiosqlite:///:memory:\n", encoding="utf-8")
    dsn_file.chmod(0o600)
    monkeypatch.setenv(auth_keys.MANAGEMENT_DSN_FILE_ENV, str(dsn_file))
    monkeypatch.setattr(api_key_operations, "ensure_key_schema", AsyncMock(return_value=False))

    async def bootstrap(settings: object, request: object, *, deliver) -> BootstrapResult:
        await deliver(created.key)
        return created

    monkeypatch.setattr(access_operations, "bootstrap_admin", bootstrap)
    monkeypatch.setattr(auth_bootstrap, "operator_identity", lambda: "op@host")

    code = cli.main([*_BOOTSTRAP, "--secret-output", "./k.key"])

    assert code == 0, capsys.readouterr().err
    expected = in_project_subdirectory / "k.key"
    assert expected.is_file()
    assert not (in_project_subdirectory.parent / "k.key").exists()
    assert json.loads(capsys.readouterr().out)["secret_written_to"] == str(expected)


@pytest.fixture
def activated_from_subdirectory(
    in_project_subdirectory: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Activate the project from its subdirectory and return the subdirectory."""
    monkeypatch.setattr(project_module, "_ACTIVE", None)
    project = project_module.find_project()
    assert project is not None
    project_module.activate_project(project)
    return in_project_subdirectory


def test_a_relative_body_file_is_read_from_where_the_user_stood(
    activated_from_subdirectory: Path,
) -> None:
    """A relative body file is read from the invocation directory; an absolute one as is."""
    (activated_from_subdirectory / "body.yaml").write_text("name: demo\n", encoding="utf-8")

    assert bodies.read_document("body.yaml") == {"name": "demo"}
    absolute = activated_from_subdirectory / "body.yaml"
    assert bodies.read_document(str(absolute)) == {"name": "demo"}


def test_a_body_read_from_stdin_ignores_the_invocation_directory(
    activated_from_subdirectory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``-`` reads the body from stdin wherever the command ran."""
    monkeypatch.setattr("sys.stdin", io.StringIO("name: demo\n"))

    assert bodies.read_document("-") == {"name": "demo"}


def test_a_relative_config_is_found_from_where_the_user_stood(
    in_project_subdirectory: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """A relative ``--config`` is found from the invocation directory."""
    monkeypatch.setattr(project_module, "_ACTIVE", None)
    (in_project_subdirectory / "profiles.yaml").write_text(
        "profiles:\n  default:\n    tenant: DEMO\n", encoding="utf-8"
    )

    code = cli.main(["me", "--config", "profiles.yaml", "-o", "json"])

    assert "does not exist" not in capsys.readouterr().err
    assert code != 2


def test_invocation_cwd_falls_back_to_the_cwd_once_the_process_moves_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorded invocation directory applies only while the process stays where it moved."""
    monkeypatch.setattr(project_module, "_INVOCATION", (tmp_path / "origin", tmp_path))
    monkeypatch.chdir(tmp_path)
    assert project_module.invocation_cwd() == tmp_path / "origin"

    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    assert project_module.invocation_cwd() == (tmp_path / "elsewhere").resolve()


def _checkout_under_a_stray_project(tmp_path: Path) -> tuple[Path, Path]:
    """Return a project root and a checkout inside it, both resolved."""
    home = scaffold(tmp_path / "h")
    checkout = home / "co"
    (checkout / "config" / "sources").mkdir(parents=True)
    (checkout / "config" / "sources" / "connectors.yaml").write_text(
        "connectors: {}\n", encoding="utf-8"
    )
    return home.resolve(), checkout.resolve()


def test_a_nearer_checkout_stops_the_walk_before_an_ancestor_marker(tmp_path: Path) -> None:
    """Discovery stops at the checkout and never reaches the project marker above it."""
    _home, checkout = _checkout_under_a_stray_project(tmp_path)
    (checkout / "src").mkdir()

    assert project_module.find_project(checkout) is None
    assert project_module.find_project(checkout / "src") is None
    assert project_module.find_legacy_checkout(checkout / "src") == checkout


def test_a_projects_own_config_directory_still_resolves_to_the_project(tmp_path: Path) -> None:
    """Every scaffolded project ships config/sources/connectors.yaml next to its marker."""
    home, _checkout = _checkout_under_a_stray_project(tmp_path)
    (home / "config" / "sources").mkdir(parents=True)
    (home / "config" / "sources" / "connectors.yaml").write_text(
        "connectors: {}\n", encoding="utf-8"
    )

    project = project_module.find_project(home / "config")

    assert project is not None and project.root == home


def test_main_keeps_the_checkout_and_its_write_guard_under_a_stray_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """``main`` uses no project under a stray marker and keeps the checkout's write guard."""
    _home, checkout = _checkout_under_a_stray_project(tmp_path)
    monkeypatch.chdir(checkout)
    monkeypatch.delenv("HARBORRAG_PROJECT", raising=False)
    monkeypatch.delenv("HARBORRAG_CONTROL_DB_URL", raising=False)

    cli.main(["me", "-o", "json"])

    assert "using project" not in capsys.readouterr().err
    assert project_module.active_project() is None
    assert checkout_write_refusal() is not None


@pytest.mark.parametrize(
    "argv",
    [
        ["me", "--config", "-"],
        ["settings", "export", "--file", "-"],
        ["settings", "import", "-"],
        [*_BOOTSTRAP, "--secret-output", "-"],
    ],
    ids=["config", "export-file", "import-file", "secret-output"],
)  # fmt: skip
def test_a_dash_is_refused_where_the_command_cannot_use_stdin_or_stdout(
    argv: list[str], in_project_subdirectory: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A path option that cannot read stdin or write stdout refuses ``-`` as a usage error."""
    code = cli.main(argv)

    assert code == 2
    assert "'-'" in capsys.readouterr().err
    assert not (in_project_subdirectory / "-").exists()
