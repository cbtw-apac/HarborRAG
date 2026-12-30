"""Regression checks for the monitoring stack's entrypoint, scripts/deployment/observability.sh."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
OBSERVABILITY_SCRIPT = ROOT / "scripts/deployment/observability.sh"


_OBSERVABILITY_FAKE_DOCKER = """#!/usr/bin/env sh
printf '%s POSTGRES_DB=%s\\n' "$*" "${POSTGRES_DB:-}" >> "$DOCKER_LOG"
case " $* " in
  *" network inspect "*) [ -z "${NETWORK_ABSENT:-}" ] ;;
  *" exec "*" postgres "*)
    cat > "$DOCKER_STDIN"
    printf '%s' "${HARBORRAG_MONITOR_PASSWORD:-}" > "$DOCKER_STDIN.password" ;;
esac
"""


def _observability_project(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """Copy the launcher, its helpers and template; return it with a fake docker."""
    for relative in (
        "scripts/deployment/observability.sh",
        "scripts/deployment/common/dev-checks.sh",
        "env-example/.env.monitoring.example",
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes())
    (tmp_path / "env").mkdir()
    (tmp_path / "env/.env.database").write_text(
        "POSTGRES_USER=owner\nPOSTGRES_PASSWORD=owner-secret\nPOSTGRES_DB=harborrag\n",
        encoding="utf-8",
    )
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    (fake_bin / "docker").write_text(_OBSERVABILITY_FAKE_DOCKER, encoding="utf-8")
    (fake_bin / "docker").chmod(0o755)
    env = {
        **{key: value for key, value in os.environ.items() if key != "POSTGRES_DB"},
        "DOCKER_LOG": str(tmp_path / "docker.log"),
        "DOCKER_STDIN": str(tmp_path / "stdin"),
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
    }
    return tmp_path / "scripts/deployment/observability.sh", env


def _run_observability(
    script: Path, env: dict[str, str], *arguments: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *arguments],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        text=True,
    )


def _docker_calls(tmp_path: Path) -> str:
    log = tmp_path / "docker.log"
    return log.read_text(encoding="utf-8") if log.exists() else ""


@pytest.mark.unit
def test_observability_entrypoint_documents_its_commands() -> None:
    script = OBSERVABILITY_SCRIPT.read_text(encoding="utf-8")

    assert OBSERVABILITY_SCRIPT.stat().st_mode & stat.S_IXUSR
    assert script.startswith("#!/usr/bin/env bash\nset -euo pipefail\n")
    for command in (
        "  bootstrap ",
        "  up ",
        "  down [--volumes] ",
        "  status ",
        "  logs [SERVICE...] ",
    ):
        assert command in script
    assert "db-access" not in script
    assert "HARBORRAG_OBSERVER" not in script
    assert 'MONITORING_ENV_FILE="${MONITORING_ENV_FILE:-env/.env.monitoring}"' in script


@pytest.mark.unit
def test_observability_bootstrap_writes_protected_generated_passwords_once(
    tmp_path: Path,
) -> None:
    script, env = _observability_project(tmp_path)
    monitoring = tmp_path / "env/.env.monitoring"

    def passwords() -> list[str]:
        result = _run_observability(script, env, "bootstrap")
        assert result.returncode == 0, result.stderr
        text = monitoring.read_text(encoding="utf-8")
        values = [
            re.findall(rf"^{name}=(.*)$", text, re.MULTILINE)
            for name in ("GRAFANA_ADMIN_PASSWORD", "HARBORRAG_MONITOR_PASSWORD")
        ]
        assert all(len(found) == 1 and re.fullmatch(r"[0-9a-f]{64}", found[0]) for found in values)
        return [found[0] for found in values]

    first = passwords()

    assert passwords() == first
    assert monitoring.stat().st_mode & 0o777 == 0o600
    assert _docker_calls(tmp_path) == ""


@pytest.mark.unit
def test_observability_up_passes_compose_only_the_database_name(tmp_path: Path) -> None:
    script, env = _observability_project(tmp_path)
    assert _run_observability(script, env, "bootstrap").returncode == 0

    result = _run_observability(script, env, "up")

    assert result.returncode == 0, result.stderr
    compose_calls = [
        line
        for line in _docker_calls(tmp_path).splitlines()
        if "docker-compose.monitoring.yml" in line
    ]
    assert any("docker-compose.monitoring.yml up --detach --wait" in line for line in compose_calls)
    assert all(line.endswith("POSTGRES_DB=harborrag") for line in compose_calls)
    assert not any(".env.database" in line for line in compose_calls)
    assert "OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318" in result.stdout
    for restart in ("dev.sh api", "dev.sh worker", "mcp.sh --http"):
        assert restart in result.stdout


@pytest.mark.unit
def test_observability_up_names_the_fix_when_the_data_network_is_missing(
    tmp_path: Path,
) -> None:
    script, env = _observability_project(tmp_path)
    assert _run_observability(script, env, "bootstrap").returncode == 0

    result = _run_observability(script, {**env, "NETWORK_ABSENT": "1"}, "up")

    assert result.returncode == 2
    assert "scripts/deployment/dev.sh data" in result.stderr
    assert " up " not in _docker_calls(tmp_path)


@pytest.mark.unit
def test_observability_up_creates_the_monitor_login_with_the_password_outside_argv(
    tmp_path: Path,
) -> None:
    script, env = _observability_project(tmp_path)
    assert _run_observability(script, env, "bootstrap").returncode == 0
    password = re.findall(
        r"^HARBORRAG_MONITOR_PASSWORD=(.*)$",
        (tmp_path / "env/.env.monitoring").read_text(encoding="utf-8"),
        re.MULTILINE,
    )[0]

    result = _run_observability(script, env, "up")

    assert result.returncode == 0, result.stderr
    calls = _docker_calls(tmp_path)
    grant = calls.index(
        "docker-compose.database.yml exec -T -e HARBORRAG_MONITOR_PASSWORD postgres"
    )
    assert grant < calls.index("docker-compose.monitoring.yml up --detach")
    assert password not in calls
    assert (tmp_path / "stdin.password").read_text(encoding="utf-8") == password
    role_sql = (tmp_path / "stdin").read_text(encoding="utf-8")
    assert "\\getenv monitor_password HARBORRAG_MONITOR_PASSWORD" in role_sql
    assert "PASSWORD :'monitor_password'" in role_sql
    assert "GRANT pg_monitor TO harborrag_monitor;" in role_sql
    assert "DROP ROLE IF EXISTS harborrag_observer;" in role_sql
    assert "GRANT SELECT" not in role_sql


@pytest.mark.unit
def test_observability_up_refuses_a_blank_monitor_password(tmp_path: Path) -> None:
    script, env = _observability_project(tmp_path)
    monitoring = tmp_path / "env/.env.monitoring"
    assert _run_observability(script, env, "bootstrap").returncode == 0
    monitoring.write_text(
        re.sub(
            r"^HARBORRAG_MONITOR_PASSWORD=.*$",
            "HARBORRAG_MONITOR_PASSWORD=",
            monitoring.read_text(encoding="utf-8"),
            flags=re.MULTILINE,
        ),
        encoding="utf-8",
    )

    result = _run_observability(script, env, "up")

    assert result.returncode == 2
    assert "HARBORRAG_MONITOR_PASSWORD is blank in env/.env.monitoring" in result.stderr
    assert "bootstrap" in result.stderr
    assert " exec " not in _docker_calls(tmp_path)
    assert " up " not in _docker_calls(tmp_path)
