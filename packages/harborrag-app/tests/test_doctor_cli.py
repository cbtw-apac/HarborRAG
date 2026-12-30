"""doctor reports layered readiness and keeps the JSON envelope stable."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest
from app_test_fixtures import MockAppService
from doctor_test_support import project, reachable, readiness, unreachable

from harborrag_app.cli import invoke as cli_runner
from harborrag_app.cli import main as cli
from harborrag_app.cli.doctor import environment, probes
from harborrag_app.cli.doctor.checks import Check, DoctorReport
from harborrag_app.cli.exit_codes import UNAVAILABLE, USAGE
from harborrag_app.cli.project import activate_from_argv

pytestmark = pytest.mark.unit


def test_report_is_ok_only_when_required_checks_pass() -> None:
    """The report is ok only when every required check passes, whatever the warnings and skips."""
    report = DoctorReport(
        (
            Check("a", "config", "ok", "fine"),
            Check("b", "services", "warn", "slow", required=False),
            Check("c", "durable", "skip", "not requested", required=False),
        )
    )
    assert report.ok is True
    assert report.as_payload()["summary"] == {"ok": 1, "fail": 0, "warn": 1, "skip": 1}

    failed = DoctorReport((Check("a", "config", "fail", "missing"),))
    assert failed.ok is False


def test_probes_report_unreachable_ports() -> None:
    """The TCP and HTTP probes report a port nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    assert probes.tcp_reachable("127.0.0.1", free_port, timeout=0.2) is not None
    assert probes.http_ok(f"http://127.0.0.1:{free_port}/readyz", timeout=0.2) is not None


def test_doctor_json_lists_checks_and_fails_on_missing_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """JSON output lists every check and exits unavailable when a service is down."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    code = cli.main(["doctor", "-o", "json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == UNAVAILABLE
    assert payload["ready"] is False
    names = {check["name"]: check for check in payload["checks"]}
    assert names["project"]["status"] == "ok"
    assert names["models catalog"]["status"] == "ok"
    assert names["source path"]["status"] == "warn"
    assert names["qdrant"]["status"] == "fail"
    assert names["temporal"]["status"] == "fail"
    assert payload["diagnostics"]["runtime"]["ready"] is True


def test_doctor_flags_a_blank_provider_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A blank provider key fails the models catalog, naming the variables."""
    project(tmp_path, monkeypatch, api_key=None)
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["models catalog"]["status"] == "fail"
    detail = checks["models catalog"]["detail"]
    assert "HARBORRAG_CHAT_API_KEY" in detail
    assert "HARBORRAG_EMBED_API_KEY" in detail


def test_doctor_ignores_variables_in_commented_out_model_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A variable named only in a commented-out part of the model catalog is not required."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    models = tmp_path / "config" / "models" / "models.yaml"
    models.write_text(
        models.read_text(encoding="utf-8")
        + "# memory:\n#   deployments:\n#     - api_key: ${HARBORRAG_MEMORY_API_KEY}\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("HARBORRAG_MEMORY_API_KEY", raising=False)
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["models catalog"]["status"] == "ok"


@pytest.mark.parametrize("extra", ["notes: first\n", "embed:\n  default_model: primary\n"])
def test_doctor_fails_a_model_config_the_model_loader_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extra: str
) -> None:
    """The model loader refuses an unknown top-level key and a repeated one."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    models = tmp_path / "config" / "models" / "models.yaml"
    models.write_text(models.read_text(encoding="utf-8") + extra, encoding="utf-8")
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["models catalog"]["status"] == "fail"
    assert "sk-test" not in checks["models catalog"]["detail"]


def test_doctor_fails_the_connector_catalog_when_one_definition_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One invalid connector definition fails the catalog check, naming it."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    connectors = tmp_path / "config" / "sources" / "connectors.yaml"
    connectors.write_text(
        connectors.read_text(encoding="utf-8")
        + "  broken:\n    provider: jira\n    settings:\n      not_a_field: 1\n",
        encoding="utf-8",
    )
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    catalog = checks["connectors catalog"]
    assert catalog["status"] == "fail"
    assert "broken" in catalog["detail"]
    assert "workspace" in catalog["detail"]


def test_doctor_always_runs_the_runtime_health_check_for_temporal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The Temporal row comes from the runtime health check, not from a port probe."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    readiness(monkeypatch, postgres=True, temporal=None)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["temporal"]["status"] == "ok"


@pytest.mark.parametrize("option", ["--temporal", "--json"])
def test_doctor_rejects_the_removed_options(
    option: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The removed ``--temporal`` and ``--json`` options are usage errors."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    assert cli.main(["doctor", option]) == USAGE


def test_doctor_fails_with_the_unavailable_code_when_a_readiness_check_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed readiness check exits unavailable and shows in the services group."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    readiness(monkeypatch, postgres=True, redis=False)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    code = cli.main(["doctor", "-o", "json"])

    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert code == UNAVAILABLE
    assert checks["postgres"]["status"] == "ok"
    assert checks["redis"]["status"] == "fail"
    assert checks["redis"]["group"] == "services"


def test_doctor_a_configuration_failure_outranks_a_service_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configuration failure exits 1 even when services are down too."""
    project(tmp_path, monkeypatch, api_key=None)
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    assert cli.main(["doctor", "-o", "json"]) == 1


def test_doctor_lists_the_tenants_that_hold_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The payload lists the tenants that hold data."""

    class TwoTenants(MockAppService):
        async def tenants_with_data(self) -> list[str]:
            return ["DEFAULT", "acme"]

    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", TwoTenants)

    assert cli.main(["doctor", "-o", "json"]) == 0

    assert json.loads(capsys.readouterr().out)["tenants"] == ["DEFAULT", "acme"]


def test_doctor_without_a_project_still_runs_legacy_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a project, doctor warns about it and still runs the other checks."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HARBORRAG_PROJECT", raising=False)
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["project"]["status"] == "warn"
    assert checks["connectors catalog"]["status"] == "fail"


def test_doctor_human_output_lists_every_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The table output lists every check, its hint and the tenants."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["--no-color", "doctor", "-o", "table"])

    out = capsys.readouterr().out
    assert "qdrant" in out and "docker compose up -d" in out
    assert "Tenants" in out


def test_doctor_reports_missing_optional_clients_with_the_extra_to_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing optional client fails the packages check and names the extra to install."""
    import importlib.util

    from harborrag_app.cli.doctor import environment as suite

    project(tmp_path, monkeypatch, api_key="sk-test")
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        suite.importlib.util,
        "find_spec",
        lambda name, *a: None if name == "qdrant_client" else real_find_spec(name, *a),
    )

    cli.main(["doctor", "-o", "json"])

    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["python packages"]["status"] == "fail"
    assert "qdrant-client" in checks["python packages"]["detail"]
    assert 'pip install "harborrag[local]"' in checks["python packages"]["hint"]


def test_doctor_reports_installed_clients_as_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Installed clients pass the packages check."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["python packages"]["status"] == "ok"


def test_doctor_warns_about_blank_connector_credentials_and_still_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Blank connector credentials warn and name the connector and its variables, and doctor exits 0."""
    project(tmp_path, monkeypatch, api_key="sk-test", connectors="github")
    for name in ("GITHUB_TOKEN", "GITHUB_REPOSITORY_URL"):
        monkeypatch.delenv(name, raising=False)
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    code = cli.main(["doctor", "-o", "json"])

    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    credentials = checks["connector credentials"]
    assert code == 0
    assert credentials["status"] == "warn"
    assert credentials["required"] is False
    assert "github" in credentials["detail"]
    assert "GITHUB_TOKEN" not in credentials["detail"]
    assert "github: GITHUB_REPOSITORY_URL, GITHUB_TOKEN" in credentials["hint"]


def test_doctor_names_only_the_blank_variables_never_their_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The credentials hint names only blank variables and never prints a set value."""
    project(tmp_path, monkeypatch, api_key="sk-test", connectors="github")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY_URL", "https://example.invalid/demo-repo")
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    out = capsys.readouterr().out
    checks = {c["name"]: c for c in json.loads(out)["checks"]}
    assert "github: GITHUB_TOKEN" in checks["connector credentials"]["hint"]
    assert "GITHUB_REPOSITORY_URL" not in checks["connector credentials"]["hint"]
    assert "demo-repo" not in out


def test_doctor_judges_the_local_source_root_not_a_catalog_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unset local source root warns with its own hint, apart from the catalog variables."""
    project(tmp_path, monkeypatch, api_key="sk-test", connectors="github")
    monkeypatch.delenv("HARBORRAG_LOCAL_SOURCE_ROOT", raising=False)
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    code = cli.main(["doctor", "-o", "json"])

    row = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}["source path"]
    assert code == 0
    assert row["status"] == "warn"
    assert row["required"] is False
    assert "HARBORRAG_LOCAL_SOURCE_ROOT" in row["detail"]
    assert "unset" in row["detail"]
    assert "CLI" in row["detail"] and "API refuses" in row["detail"]
    assert "HARBORRAG_LOCAL_SOURCE_ROOT" in row["hint"]
    assert "API and worker" in row["hint"]
    # The host CLI needs no root, and a container path there refuses folders on this machine.
    assert environment.env_hint("database") not in row["hint"]


def test_doctor_warns_when_the_local_source_root_is_missing_on_this_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A local source root that exists only in containers warns without printing its path."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    monkeypatch.setenv("HARBORRAG_LOCAL_SOURCE_ROOT", str(tmp_path / "container-only"))
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    code = cli.main(["doctor", "-o", "json"])

    row = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}["source path"]
    assert code == 0
    assert row["status"] == "warn"
    assert row["required"] is False
    assert "container-only" not in json.dumps(row)


def test_report_separates_readiness_from_the_raw_fail_count() -> None:
    """`ready` decides the exit code, while `summary.fail` counts optional failures too."""
    report = DoctorReport(
        (
            Check("a", "config", "ok", "fine"),
            Check("temporal", "durable", "fail", "unreachable", required=False),
        )
    )

    payload = report.as_payload()
    assert report.ok is True
    assert payload["ready"] is True
    assert payload["summary"]["fail"] == 1


def test_doctor_converts_an_escaping_exception_into_the_error_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`service.health()` is called outside any except block inside run_doctor.

    A factory failure is already reported as a check. A raising `health()` is not, so
    without the boundary in the command it would reach the interpreter as a traceback, and
    `-o json` consumers would get no envelope at all.
    """

    class UnreportableHealth(MockAppService):
        def health(self):
            raise RuntimeError("postgresql://harbor:hunter2@db:5432/harborrag is unreachable")

    project(tmp_path, monkeypatch, api_key="sk-test")
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", UnreportableHealth)

    assert cli.main(["doctor", "-o", "json"]) == 1

    captured = capsys.readouterr()
    assert json.loads(captured.err)["error"]["code"] == "internal_error"
    assert "hunter2" not in captured.out + captured.err
    assert "Traceback" not in captured.err


def test_an_unhealthy_temporal_blocks_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unhealthy Temporal fails a required check and blocks readiness."""

    class UnhealthyTemporal(MockAppService):
        async def runtime_health(self):
            from harborrag_runtime.application import AppResponse

            return AppResponse(ok=False, error="temporal is unreachable")

    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    readiness(monkeypatch, postgres=True, temporal=None)
    monkeypatch.setattr(cli_runner, "runtime_app_service", UnhealthyTemporal)

    assert cli.main(["doctor", "-o", "json"]) == UNAVAILABLE

    payload = json.loads(capsys.readouterr().out)
    temporal = {c["name"]: c for c in payload["checks"]}["temporal"]
    assert temporal["status"] == "fail"
    assert temporal["required"] is True
    assert payload["ready"] is False


def test_doctor_exits_zero_when_every_check_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Doctor exits 0 and reports ready when every check passes."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    assert cli.main(["doctor", "-o", "json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is True
    assert payload["tenants"] == []


def test_doctor_builds_the_application_service_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One doctor run builds the application service once."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    unreachable(monkeypatch)
    calls: list[int] = []

    def factory() -> MockAppService:
        calls.append(1)
        return MockAppService()

    monkeypatch.setattr(cli_runner, "runtime_app_service", factory)

    cli.main(["doctor", "-o", "json"])

    assert len(calls) == 1
    assert json.loads(capsys.readouterr().out)["diagnostics"]["runtime"]["ready"] is True


def test_doctor_reports_the_project_main_activated_even_when_it_is_world_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--project` is the opt-in, so doctor must not re-run discovery and trip its safety rule."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    tmp_path.chmod(0o777)
    monkeypatch.chdir(tmp_path.parent)
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["--project", str(tmp_path), "doctor", "-o", "json"])

    out = capsys.readouterr().out
    checks = {c["name"]: c for c in json.loads(out)["checks"]}
    assert checks["project"]["status"] == "ok"


def test_doctor_inside_an_unsafe_directory_fails_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A world-writable project directory fails with a message, not a traceback."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    tmp_path.chmod(0o777)

    assert cli.main(["doctor", "-o", "json"]) == 1

    captured = capsys.readouterr()
    assert "world-writable" in captured.err and "Traceback" not in captured.err


def _doctor_checks(capsys: pytest.CaptureFixture[str]) -> dict[str, dict]:
    return {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}


def _checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, api_key: str | None) -> None:
    """Lay out a repository checkout, which has the project's catalogs but no harborrag.yaml."""
    project(tmp_path, monkeypatch, api_key=api_key)
    (tmp_path / "harborrag.yaml").unlink()
    monkeypatch.delenv("HARBORRAG_CONTROL_DB_URL", raising=False)


def test_doctor_fails_object_store_with_bad_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rejected object-store credentials fail the check with the S3 code and a hint."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    monkeypatch.setattr(probes, "s3_credentials", lambda *a, **k: "InvalidAccessKeyId")
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    store = _doctor_checks(capsys)["object store"]
    assert store["status"] == "fail"
    assert "InvalidAccessKeyId" in store["detail"]
    assert "HARBORRAG_OBJECT_STORE_ACCESS_KEY_ID" in store["hint"]


def test_doctor_checks_a_filesystem_object_store_without_probing_s3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A filesystem object store is checked on disk, and S3 is never probed."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    probed: list[object] = []
    monkeypatch.setattr(probes, "s3_credentials", lambda *a, **k: probed.append(a) or "Denied")
    monkeypatch.setenv("HARBORRAG_OBJECT_STORE_PROVIDER", "filesystem")
    monkeypatch.setenv("HARBORRAG_OBJECT_STORE_ROOT", str(tmp_path / "objects"))
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    store = _doctor_checks(capsys)["object store"]
    assert probed == []
    assert store["status"] == "ok"
    assert "filesystem" in store["detail"]


def test_doctor_fails_a_filesystem_object_store_it_cannot_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A filesystem object store below a file fails, with a hint naming its root setting."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("HARBORRAG_OBJECT_STORE_PROVIDER", "filesystem")
    monkeypatch.setenv("HARBORRAG_OBJECT_STORE_ROOT", str(blocker / "objects"))
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    store = _doctor_checks(capsys)["object store"]
    assert store["status"] == "fail"
    assert "HARBORRAG_OBJECT_STORE_ROOT" in store["hint"]


def test_doctor_skips_an_in_memory_object_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An in-memory object store is skipped as optional."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    monkeypatch.setattr(probes, "s3_credentials", lambda *a, **k: "Denied")
    monkeypatch.setenv("HARBORRAG_OBJECT_STORE_PROVIDER", "memory")
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    store = _doctor_checks(capsys)["object store"]
    assert store["status"] == "skip"
    assert store["required"] is False


def test_doctor_warns_on_checkout_sqlite_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A checkout on the SQLite fallback warns and points at the database env file."""
    _checkout(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    control = _doctor_checks(capsys)["control db"]
    assert control["status"] == "warn"
    assert control["required"] is False
    assert "env/.env.database" in control["hint"]


def test_doctor_has_no_control_db_check_in_project_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A project has no control-database row."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    monkeypatch.delenv("HARBORRAG_CONTROL_DB_URL", raising=False)
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    assert "control db" not in _doctor_checks(capsys)


def test_doctor_hints_name_the_checkout_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """In a checkout, hints name its env files and dev.sh, not Compose."""
    _checkout(tmp_path, monkeypatch, api_key=None)
    unreachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    checks = _doctor_checks(capsys)
    assert "env/.env.models" in checks["models catalog"]["hint"]
    assert "scripts/deployment/dev.sh data" in checks["qdrant"]["hint"]
    assert "docker compose up -d" not in checks["qdrant"]["hint"]


def test_doctor_warns_when_the_object_store_credentials_cannot_be_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Credentials that cannot be verified without botocore warn as optional."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    monkeypatch.setattr(probes, "s3_credentials", lambda *a, **k: "unverified")
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    cli.main(["doctor", "-o", "json"])

    store = _doctor_checks(capsys)["object store"]
    assert store["status"] == "warn"
    assert store["required"] is False
    assert "credentials not verified: botocore not installed" in store["detail"]


def test_s3_credentials_probe_without_botocore_is_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without botocore the credentials probe answers unverified."""
    import importlib.util

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **k: None if name == "botocore" else real_find_spec(name, *a, **k),
    )

    assert probes.s3_credentials("http://x:9000", None, "k", "s", None) == "unverified"


def test_s3_credentials_probe_reports_only_a_code_for_an_unreachable_endpoint() -> None:
    """An unreachable endpoint gives only a code, never the key or the secret."""
    pytest.importorskip("botocore")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    result = probes.s3_credentials(f"http://127.0.0.1:{port}", None, "AKIDSECRET", "hunter2", None)

    assert result == "unreachable"


def test_s3_access_denied_counts_as_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """AccessDenied on the bucket listing still proves the credentials authenticate."""
    pytest.importorskip("botocore")
    import botocore.session
    from botocore.exceptions import ClientError

    class Client:
        def list_buckets(self):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "ListBuckets")

    class Session:
        def create_client(self, *a, **k):
            return Client()

    monkeypatch.setattr(botocore.session, "get_session", lambda: Session())

    assert probes.s3_credentials("http://x:9000", None, "k", "s", None) is None


def test_s3_rejected_credentials_report_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rejected credentials report the S3 error code."""
    pytest.importorskip("botocore")
    import botocore.session
    from botocore.exceptions import ClientError

    class Client:
        def list_buckets(self):
            raise ClientError({"Error": {"Code": "SignatureDoesNotMatch"}}, "ListBuckets")

    class Session:
        def create_client(self, *a, **k):
            return Client()

    monkeypatch.setattr(botocore.session, "get_session", lambda: Session())

    assert probes.s3_credentials("http://x:9000", None, "k", "s", None) == "SignatureDoesNotMatch"


def test_env_hint_outside_project_and_checkout_names_checkout_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside a project and a checkout, hints name the checkout's files."""
    monkeypatch.chdir(tmp_path)

    assert environment.env_hint("models") == "env/.env.models"
    assert environment.env_hint("services") == "scripts/deployment/dev.sh data"


def test_env_hint_in_a_project_names_its_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a project, hints name its .env file and docker compose."""
    project(tmp_path, monkeypatch, api_key="sk-test")
    activate_from_argv([])

    assert environment.env_hint("models") == ".env"
    assert environment.env_hint("services") == "docker compose up -d"


def test_doctor_control_plane_hint_says_shell_in_checkout_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """In a checkout, a failed control plane hints at the shell, not the database env file."""

    class Broken:
        def __init__(self) -> None:
            raise RuntimeError("boom")

    _checkout(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", Broken)

    cli.main(["doctor", "-o", "json"])

    plane = _doctor_checks(capsys)["control plane"]
    assert "shell" in plane["hint"]
    assert "env/.env.database" not in plane["hint"]


@pytest.mark.acl
def test_doctor_runs_no_corpus_mode_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Doctor reports no corpus-mode row, because tenant access comes only from grants.

    Kills: the corpus-mode check kept in the doctor suite.
    """
    project(tmp_path, monkeypatch, api_key="sk-test")
    reachable(monkeypatch)
    monkeypatch.setattr(cli_runner, "runtime_app_service", MockAppService)

    code = cli.main(["doctor", "-o", "json"])

    checks = _doctor_checks(capsys)
    assert code == 0
    assert "corpus mode" not in checks
    assert "runtime settings" not in checks
