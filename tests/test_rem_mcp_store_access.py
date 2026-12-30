"""The step that gives the MCP server's read-only Postgres logins and RustFS user their passwords."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

from harborrag_runtime.config.checkout import RENAMED_OBJECT_STORE_VARIABLES

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
POLICY = "deploy/compose/rustfs/mcp-reader-policy.json"
RUSTFS_SCRIPT = "scripts/deployment/common/mcp-rustfs-user.sh"
PROJECT_FILES = (
    "scripts/deployment/dev.sh",
    "scripts/deployment/common/dev-checks.sh",
    RUSTFS_SCRIPT,
    POLICY,
)
SET_PASSWORD = "ALTER ROLE harborrag_mcp LOGIN PASSWORD :'mcp_password';"
SET_SEARCH_PASSWORD = "ALTER ROLE harborrag_search LOGIN PASSWORD :'search_password';"
SEARCH_ROLE_MISSING = (
    "harborrag_search does not exist yet: start the API once so the migrations create it, "
    "then run mcp-access again"
)
FAKE_DOCKER = """#!/usr/bin/env sh
printf '%s\\n' "$*" >> "$DOCKER_LOG"
case " $* " in
  *" exec "*" postgres "*)
    cat > "$DOCKER_STDIN.postgres"
    printf '%s' "${POSTGRES_MCP_PASSWORD:-}" > "$DOCKER_STDIN.postgres-password"
    printf '%s' "${POSTGRES_SEARCH_PASSWORD:-}" > "$DOCKER_STDIN.search-password" ;;
  *" run "*" rustfs-cli "*)
    cat > "$DOCKER_STDIN.rustfs"
    printf '%s' "${RUSTFS_MCP_PASSWORD:-}" > "$DOCKER_STDIN.rustfs-password" ;;
esac
"""


FAKE_RC = """#!/usr/bin/env sh
printf '%s\\n' "$*" >> "$RC_LOG"
printf '%s' "$RC_HOST_harborrag" > "$RC_LOG.login"
case " $* " in *" policy create "*) cat "$(eval echo "\\${$#}")" > "$RC_LOG.policy" ;; esac
"""


def _project(tmp_path: Path, database: str) -> tuple[Path, dict[str, str]]:
    for relative in PROJECT_FILES:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes())
    (tmp_path / "env").mkdir()
    (tmp_path / "env/.env.database").write_text(database, encoding="utf-8")
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    (fake_bin / "docker").write_text(FAKE_DOCKER, encoding="utf-8")
    (fake_bin / "docker").chmod(0o755)
    env = {
        **os.environ,
        "DOCKER_LOG": str(tmp_path / "docker.log"),
        "DOCKER_STDIN": str(tmp_path / "stdin"),
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
    }
    return tmp_path / "scripts/deployment/dev.sh", env


def _dev(script: Path, env: dict[str, str], *command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *command],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        text=True,
    )


def _mcp_access(script: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _dev(script, env, "mcp-access")


def _api_signs_in_with(project: Path, password: str, *, host: str) -> None:
    """Write an API env file whose access URL names ``harborrag_search`` at ``host``."""
    url = f"postgresql+asyncpg://harborrag_search:{password}@{host}:5432/harborrag"
    (project / "env/.env.api").write_text(f"HARBORRAG_ACCESS_DB_URL={url}\n", encoding="utf-8")


def _value(path: Path, name: str) -> str:
    match = re.search(rf"^{name}=(.*)$", path.read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None
    return match.group(1)


@pytest.mark.acl
def test_mcp_access_generates_passwords_and_hands_them_over_outside_argv(tmp_path: Path) -> None:
    """Blank passwords are generated, kept in the env file and passed only through the env.

    Mutants killed: the ``harborrag_search`` password not generated, put on the docker
    command line instead of the environment, or never set with ``ALTER ROLE``.
    """
    script, env = _project(tmp_path, "POSTGRES_DB=harborrag\nPOSTGRES_MCP_PASSWORD=\n")
    database = tmp_path / "env/.env.database"

    result = _mcp_access(script, env)

    assert result.returncode == 0, result.stderr
    assert "Start or restart the MCP server to use them: scripts/deployment/mcp.sh --http" in (
        result.stdout
    )
    postgres_password = _value(database, "POSTGRES_MCP_PASSWORD")
    search_password = _value(database, "POSTGRES_SEARCH_PASSWORD")
    rustfs_password = _value(database, "RUSTFS_MCP_PASSWORD")
    assert re.fullmatch(r"[0-9a-f]{64}", postgres_password)
    assert re.fullmatch(r"[0-9a-f]{64}", search_password)
    assert re.fullmatch(r"[0-9a-f]{64}", rustfs_password)
    assert len({postgres_password, search_password, rustfs_password}) == 3
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    calls = (tmp_path / "docker.log").read_text(encoding="utf-8")
    assert "exec -T -e POSTGRES_MCP_PASSWORD -e POSTGRES_SEARCH_PASSWORD postgres" in calls
    assert "run --rm -T --no-deps -e RUSTFS_MCP_PASSWORD rustfs-cli" in calls
    assert postgres_password not in calls
    assert search_password not in calls
    assert rustfs_password not in calls
    assert search_password not in result.stdout + result.stderr
    assert (tmp_path / "stdin.postgres-password").read_text() == postgres_password
    assert (tmp_path / "stdin.search-password").read_text() == search_password
    assert (tmp_path / "stdin.rustfs-password").read_text() == rustfs_password
    statements = (tmp_path / "stdin.postgres").read_text(encoding="utf-8")
    assert SET_PASSWORD in statements
    assert SET_SEARCH_PASSWORD in statements
    assert (tmp_path / "stdin.rustfs").read_bytes() == (ROOT / POLICY).read_bytes()


@pytest.mark.acl
@pytest.mark.parametrize("known", ["", "bootstrap-generated"], ids=["blank", "different"])
def test_mcp_access_never_replaces_the_password_the_api_signs_in_with(
    tmp_path: Path, known: str
) -> None:
    """The password in the API's access URL must be copied, not replaced by another one.

    Mutants killed: a password generated although the API already signs in with one, and a
    different one, such as bootstrap wrote earlier, set on the role. Either way the API's
    next connection to the access store is refused and every key check answers 503.
    """
    script, env = _project(tmp_path, f"POSTGRES_DB=harborrag\nPOSTGRES_SEARCH_PASSWORD={known}\n")
    database = tmp_path / "env/.env.database"
    _api_signs_in_with(tmp_path, "operator-search", host="postgres")

    refused = _mcp_access(script, env)
    untouched = _value(database, "POSTGRES_SEARCH_PASSWORD")
    role_unchanged = not (tmp_path / "stdin.postgres").exists()
    database.write_text(
        "POSTGRES_DB=harborrag\nPOSTGRES_SEARCH_PASSWORD=operator-search\n", encoding="utf-8"
    )
    accepted = _mcp_access(script, env)

    assert refused.returncode == 2
    assert "Set POSTGRES_SEARCH_PASSWORD in env/.env.database" in refused.stderr
    assert "operator-search" not in refused.stdout + refused.stderr
    assert untouched == known
    assert role_unchanged
    assert accepted.returncode == 0, accepted.stderr
    assert (tmp_path / "stdin.search-password").read_text() == "operator-search"


@pytest.mark.acl
def test_mcp_access_refuses_a_search_password_a_url_would_change(tmp_path: Path) -> None:
    """Mutant killed: an encoded password copied as it is, which the role then takes literally."""
    script, env = _project(tmp_path, "POSTGRES_DB=harborrag\nPOSTGRES_SEARCH_PASSWORD=p%40ss\n")
    _api_signs_in_with(tmp_path, "p%40ss", host="localhost")

    refused = _mcp_access(script, env)

    assert refused.returncode == 2
    assert "must use only letters, digits" in refused.stderr
    assert "p%40ss" not in refused.stdout + refused.stderr


@pytest.mark.acl
def test_mcp_access_ignores_an_access_url_of_another_database(tmp_path: Path) -> None:
    """Mutant killed: the host ignored, so an API on another database blocks this stack."""
    script, env = _project(tmp_path, "POSTGRES_DB=harborrag\nPOSTGRES_SEARCH_PASSWORD=\n")
    _api_signs_in_with(tmp_path, "elsewhere", host="db.example.com")

    result = _mcp_access(script, env)

    assert result.returncode == 0, result.stderr


@pytest.mark.acl
def test_mcp_access_keeps_passwords_an_operator_set(tmp_path: Path) -> None:
    """Passwords an operator wrote, quoted or with CRLF, are used as written and kept.

    Mutant killed: the ``harborrag_search`` password regenerated on every run, which
    would leave a running MCP server with a stale login.
    """
    script, env = _project(
        tmp_path,
        'POSTGRES_DB=harborrag\nPOSTGRES_MCP_PASSWORD="operator-postgres"\n'
        "POSTGRES_SEARCH_PASSWORD='operator-search'\n"
        "RUSTFS_MCP_PASSWORD=operator-rustfs\r\n",
    )

    first, second = _mcp_access(script, env), _mcp_access(script, env)

    assert first.returncode == second.returncode == 0, first.stderr + second.stderr
    assert "Generated" not in first.stdout + second.stdout
    assert (tmp_path / "stdin.postgres-password").read_text() == "operator-postgres"
    assert (tmp_path / "stdin.search-password").read_text() == "operator-search"
    assert (tmp_path / "stdin.rustfs-password").read_text() == "operator-rustfs"


@pytest.mark.acl
def test_bootstrap_writes_the_passwords_the_mcp_compose_file_requires(tmp_path: Path) -> None:
    """Bootstrap writes every password the MCP Compose file requires, once.

    Mutant killed: bootstrap not generating ``POSTGRES_SEARCH_PASSWORD``, so every MCP
    Compose command, ``down`` included, stops on the missing variable.
    """
    script, env = _project(tmp_path, "")
    (tmp_path / "env/.env.database").unlink()
    for template in (ROOT / "env-example").glob(".env.*.example"):
        target = tmp_path / "env-example" / template.name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(template.read_bytes())
    (tmp_path / "fake-bin/docker").write_text("#!/usr/bin/env sh\nexit 1\n", encoding="utf-8")
    env = {k: v for k, v in env.items() if k != "HARBORRAG_SECRETS_ENCRYPTION_KEY"}
    database = tmp_path / "env/.env.database"

    def bootstrap() -> tuple[str, ...]:
        result = subprocess.run(
            ["bash", str(script), "bootstrap"],
            env=env,
            capture_output=True,
            check=False,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return tuple(
            _value(database, name)
            for name in ("POSTGRES_MCP_PASSWORD", "POSTGRES_SEARCH_PASSWORD", "RUSTFS_MCP_PASSWORD")
        )

    first = bootstrap()

    assert all(re.fullmatch(r"[0-9a-f]{64}", password) for password in first)
    assert bootstrap() == first
    assert stat.S_IMODE(database.stat().st_mode) == 0o600


@pytest.mark.acl
def test_mcp_access_sets_only_the_password_and_keeps_it_out_of_the_server_log(
    tmp_path: Path,
) -> None:
    """Both logins get only a password, in one quiet transaction after both roles are found.

    Mutants killed: the ``harborrag_search`` password set outside the transaction that
    turns statement logging off, its value written into the SQL, and the check that the
    role exists removed or moved after an ``ALTER ROLE``, so a missing role no longer
    refuses before either password changes.
    """
    script, env = _project(
        tmp_path,
        "POSTGRES_DB=harborrag\nPOSTGRES_MCP_PASSWORD=pg-demo\nPOSTGRES_SEARCH_PASSWORD=search-demo\n",
    )

    result = _mcp_access(script, env)

    assert result.returncode == 0, result.stderr
    statements = (tmp_path / "stdin.postgres").read_text(encoding="utf-8").splitlines()
    assert statements[0] == "\\getenv mcp_password POSTGRES_MCP_PASSWORD"
    assert statements[1] == "\\getenv search_password POSTGRES_SEARCH_PASSWORD"
    quiet = statements.index("SET LOCAL log_statement = 'none';")
    first_change = min(statements.index(SET_PASSWORD), statements.index(SET_SEARCH_PASSWORD))
    last_change = max(statements.index(SET_PASSWORD), statements.index(SET_SEARCH_PASSWORD))
    search_check = next(
        index for index, statement in enumerate(statements) if SEARCH_ROLE_MISSING in statement
    )
    assert statements.index("BEGIN;") < quiet < search_check < first_change
    assert last_change < statements.index("COMMIT;")
    assert "SET LOCAL log_min_error_statement = panic;" in statements
    upper = "\n".join(statements).upper()
    for change in ("GRANT ", "REVOKE ", "CREATE ROLE", "DEFAULT PRIVILEGES"):
        assert change not in upper
    assert "start the API once so the migrations create it" in "\n".join(statements)
    assert "rolname = 'harborrag_search'" in statements[search_check - 1]
    assert all("pg-demo" not in statement for statement in statements)
    assert all("search-demo" not in statement for statement in statements)


def test_dev_script_names_every_renamed_store_variable_and_its_replacement(
    tmp_path: Path,
) -> None:
    """An env file written for MinIO is named line by line, without its values, on every start.

    Kills: ``dev.sh`` and ``harborrag doctor`` listing different names; a warning after
    Compose has already stopped on the missing new name; a password printed with it.
    """
    old_lines = "".join(f"{name}=old-value\n" for name in RENAMED_OBJECT_STORE_VARIABLES)
    script, env = _project(tmp_path, old_lines)
    (tmp_path / "fake-bin/docker").write_text(
        "#!/usr/bin/env sh\necho 'compose stopped' >&2\nexit 1\n", encoding="utf-8"
    )

    result = _dev(script, env, "data")

    assert result.returncode != 0
    warnings, _, _ = result.stderr.partition("compose stopped")
    for old, new in RENAMED_OBJECT_STORE_VARIABLES.items():
        assert f"still sets {old}, which is no longer read. Its replacement is {new}." in warnings
    assert "old-value" not in result.stdout + result.stderr


def test_dev_script_warns_about_no_store_variable_without_an_old_value(tmp_path: Path) -> None:
    """Kills: a blank old line, or a current name, reported as a leftover."""
    script, env = _project(tmp_path, "MINIO_MCP_PASSWORD=\nRUSTFS_ROOT_USER=harborrag\n")

    result = _dev(script, env, "data")

    assert result.returncode == 0, result.stderr
    assert "no longer read" not in result.stderr


@pytest.mark.acl
def test_store_user_script_encodes_the_root_login_and_keeps_secrets_out_of_arguments(
    tmp_path: Path,
) -> None:
    """The script hands ``rc`` a valid login URL and the policy, and no secret as an argument.

    Kills: a root password with ``@``, ``/`` or ``#`` pasted into the URL as it is, so the
    client signs in to the wrong host or with half the password; the user's secret key passed
    as an argument, which every process on the host can read.
    """
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    (fake_bin / "rc").write_text(FAKE_RC, encoding="utf-8")
    (fake_bin / "rc").chmod(0o755)
    log = tmp_path / "rc.log"

    result = subprocess.run(
        ["sh", "-c", (ROOT / RUSTFS_SCRIPT).read_text(encoding="utf-8")],
        env={
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "RC_LOG": str(log),
            "RUSTFS_ROOT_USER": "root",
            "RUSTFS_ROOT_PASSWORD": "p@ss:/w#rd %+é",
            "RUSTFS_MCP_PASSWORD": "reader-secret",
        },
        input=(ROOT / POLICY).read_text(encoding="utf-8"),
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    login = (tmp_path / "rc.log.login").read_text(encoding="utf-8")
    assert login == "http://root:p%40ss%3A%2Fw%23rd%20%25%2B%C3%A9@rustfs:9000"
    assert (tmp_path / "rc.log.policy").read_bytes() == (ROOT / POLICY).read_bytes()
    calls = log.read_text(encoding="utf-8")
    assert "admin user add harborrag harborrag-mcp --secret-from-env RUSTFS_MCP_PASSWORD" in calls
    assert "admin policy attach harborrag harborrag-mcp-read --user harborrag-mcp" in calls
    assert "reader-secret" not in calls
    assert "p@ss" not in calls


def test_rustfs_policy_reads_the_artifacts_bucket_only() -> None:
    policy = json.loads((ROOT / POLICY).read_text(encoding="utf-8"))

    granted = {
        (action, resource)
        for statement in policy["Statement"]
        if statement["Effect"] == "Allow"
        for action in statement["Action"]
        for resource in statement["Resource"]
    }
    assert granted == {
        ("s3:ListBucket", "arn:aws:s3:::harborrag-artifacts"),
        ("s3:GetObject", "arn:aws:s3:::harborrag-artifacts/*"),
    }


def test_database_volume_runs_no_role_script() -> None:
    database = yaml.safe_load(
        (ROOT / "deploy/compose/docker-compose.database.yml").read_text(encoding="utf-8")
    )

    volumes = database["services"]["postgres"]["volumes"]
    assert not any("docker-entrypoint-initdb.d" in volume for volume in volumes)
    assert not (ROOT / "deploy/compose/postgres/mcp-reader-role.sql").exists()
