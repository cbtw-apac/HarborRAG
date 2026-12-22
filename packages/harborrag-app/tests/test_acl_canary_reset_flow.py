"""``harborrag acl canary-reset`` over the real reset and in-memory stores.

Only the runtime's store opening is replaced: the engine's reset runs as it does on a
stack, over an access service and an admin service sharing one in-memory store, and over
the command's own ``OperationsSourceSink`` writing into a stateful stand-in for the
stack's operations. So these tests can say which keys still hold after a failed reset.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

import pytest
from canary_stack import InMemoryAccess, Stack, deny_creation, hermetic_cli, in_memory_access

from harborrag_app.cli import acl_canary_sink, invoke
from harborrag_app.cli import main as cli
from harborrag_app.cli.acl_canary_sink import CANARY_FOLDER
from harborrag_core.contracts.errors import HarborError, HarborPreconditionFailedError
from harborrag_core.ports.canary import CanarySourceSink
from harborrag_core.security.access_admin import MAX_ADMIN_PAGE_LIMIT
from harborrag_core.security.canary_corpus import CANARY_CORPUS, TENANT_A, TENANT_B
from harborrag_core.security.grants import CallerAccess, CallerKind
from harborrag_engine.security import (
    CanaryResetTools,
    check_reset_allowed,
    reset_canary_corpus,
)
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.security import access_operations

pytestmark = [pytest.mark.unit, pytest.mark.acl]

_TENANT_B_SOURCE = next(
    source.key
    for source in CANARY_CORPUS.sources
    for project in CANARY_CORPUS.projects
    if project.key == source.project_key and project.tenant_id == TENANT_B
)


@dataclass
class _World:
    """The in-memory stores behind the command.

    Attributes:
        access: Access and admin services over one store.
        stack: The stack's operations, registering projects and sources in that store.
        root: The project the command runs in.
    """

    access: InMemoryAccess
    stack: Stack
    root: Path

    @property
    def keys_file(self) -> Path:
        """The keys file the command writes by default."""
        return self.root / ".harborrag" / "acl-canary" / "keys.json"

    def written(self) -> dict[str, object]:
        """Return the keys file's contents."""
        content = json.loads(self.keys_file.read_text(encoding="utf-8"))
        assert isinstance(content, dict)
        return content

    def run(self, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
        """Run the reset with JSON output, and return its exit code and error output."""
        capsys.readouterr()
        code = cli.main(["acl", "canary-reset", "--yes", "-o", "json"])
        return code, capsys.readouterr().err

    def caller(self, raw_key: str) -> CallerAccess:
        """Resolve a raw key through the access service, as a request would."""
        return asyncio.run(self.access.access.context_for_key(raw_key))


@pytest.fixture
def world(cli_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    """The command over the real reset, with in-memory stores in place of the stack's."""
    hermetic_cli(cli_project, tmp_path / "home", monkeypatch)
    access = in_memory_access()
    world = _World(access, Stack(cli_project / "docs", access.store), cli_project)

    async def reset_canary(
        settings: RuntimeSettings,
        sink: CanarySourceSink,
        *,
        operator: str,
        tenants: Collection[str] | None = None,
    ) -> access_operations.CanaryResetOutcome:
        named = tenants or [tenant.tenant_id for tenant in CANARY_CORPUS.tenants]
        allowed = check_reset_allowed(CANARY_CORPUS, named, environment=settings.env)
        tools = CanaryResetTools(admin=access.admin, access=access.access, sink=sink)
        result = await reset_canary_corpus(
            tools, environment=settings.env, operator=operator, tenants=allowed
        )
        return access_operations.CanaryResetOutcome(result)

    @asynccontextmanager
    async def local_operations(*, settings: RuntimeSettings) -> AsyncIterator[Stack]:
        yield world.stack

    monkeypatch.setattr(access_operations, "reset_canary", reset_canary)
    monkeypatch.setattr(invoke, "local_operations", local_operations)
    monkeypatch.setattr(acl_canary_sink, "_POLL_INTERVAL_SECONDS", 0.0)
    return world


def _secrets(written: Mapping[str, object], field: str) -> dict[str, str]:
    values = written[field]
    assert isinstance(values, dict)
    return {str(name): str(secret) for name, secret in values.items()}


def _names(world: _World, admin: CallerAccess) -> tuple[dict[str, str], dict[str, str]]:
    """Return each user's email and each group's name in the admin's tenant, by ID."""

    async def listed() -> tuple[dict[str, str], dict[str, str]]:
        users = await world.access.admin.list_users(admin, limit=MAX_ADMIN_PAGE_LIMIT, cursor=None)
        groups = await world.access.admin.list_groups(
            admin, limit=MAX_ADMIN_PAGE_LIMIT, cursor=None
        )
        return (
            {user.user_id: user.email for user in users.items},
            {group.group_id: group.name for group in groups.items},
        )

    return asyncio.run(listed())


def _still_valid(world: _World, raw_keys: Collection[str]) -> bool:
    """Tell whether every one of ``raw_keys`` still resolves to a caller."""
    try:
        for raw_key in raw_keys:
            world.caller(raw_key)
    except HarborError:
        return False
    return True


def test_keys_file_holds_each_key_for_its_own_caller(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each named key resolves to its own owner, tenant and groups, and IDs match.

    Mutants killed: secrets swapped between key names, source IDs replaced by source
    keys, and project IDs left out.
    """
    code, err = world.run(capsys)

    written = world.written()
    admin_keys = _secrets(written, "admin_keys")
    assert code == 0, err
    for definition in CANARY_CORPUS.admins:
        admin = world.caller(admin_keys[definition.tenant_id])
        emails, _ = _names(world, admin)
        assert emails[admin.caller.id] == definition.email
    for key in CANARY_CORPUS.keys:
        caller = world.caller(_secrets(written, "keys")[key.name])
        emails, groups = _names(world, world.caller(admin_keys[key.tenant_id]))
        assert (caller.caller.kind, caller.caller.tenant_id) == (key.kind, key.tenant_id)
        assert {groups[group_id] for group_id in caller.group_ids} == set(key.group_names)
        if key.kind is CallerKind.USER:
            assert emails[caller.caller.id] == key.email
    held = {item.out.connection_id: item.out.source_id for item in world.stack.held.values()}
    assert written["source_ids"] == held
    assert written["project_ids"] == {
        project.key: project.key for project in CANARY_CORPUS.projects
    }


def test_second_reset_gives_the_same_snapshot_and_revokes_the_first_keys(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two resets in a row end in one state, and the first one's keys stop working.

    Mutant killed: the sink creates each source again on every reset, which the stack
    refuses for a connection it holds.
    """
    first_code, _ = world.run(capsys)
    first = world.written()

    second_code, err = world.run(capsys)

    assert (first_code, second_code) == (0, 0), err
    assert world.written()["snapshot"] == first["snapshot"]
    assert not _still_valid(world, _secrets(first, "keys").values())
    assert _still_valid(world, _secrets(world.written(), "keys").values())


@pytest.mark.parametrize(
    ("project", "source_type"),
    [("canary-project-a", "confluence"), ("another-project", "local_file")],
    ids=["another-type", "another-project"],
)
def test_foreign_source_in_a_canary_tenant_refuses_the_reset_before_any_write(
    world: _World, capsys: pytest.CaptureFixture[str], project: str, source_type: str
) -> None:
    """A source the corpus does not name, of any type or project, refuses the reset.

    Mutants killed: the sink's listing narrowed to local-file connections, or to one
    project, which hides the source from the guard.
    """
    world.stack.add_connection(TENANT_A, project, "rogue", source_type=source_type)

    code, err = world.run(capsys)

    assert code == 2
    assert "foreign_source" in err and "rogue" in err
    assert set(world.stack.operation_ids()) <= {"get_connection", "list_connections"}
    assert not world.keys_file.exists()


def test_run_that_finds_no_file_fails_the_reset_and_writes_no_keys_file(
    world: _World, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Workers that stop seeing the folder fail the next reset, though the counts hold.

    Mutant killed: the run's own file count unchecked, so the reset succeeds on what the
    workers saw before.
    """
    world.run(capsys)
    before = world.keys_file.read_text(encoding="utf-8")
    world.stack.host_root = tmp_path / "unmounted"

    code, err = world.run(capsys)

    assert code == 6
    assert "found 0 files" in err and "its keys may have been revoked" in err
    assert world.keys_file.read_text(encoding="utf-8") == before


def test_held_connection_of_a_later_tenant_being_removed_refuses_before_any_revocation(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    """A later tenant's connection being removed stops the reset while every key holds.

    The sink reaches that tenant only after the first one's keys are revoked, so the
    command checks every tenant's connections first. Mutants killed: that check skipped,
    and a connection being removed reused.
    """
    world.run(capsys)
    first = _secrets(world.written(), "keys")
    world.stack.held[(TENANT_B, "canary-project-b", _TENANT_B_SOURCE)].status = "deleting"

    code, err = world.run(capsys)

    assert code == 4
    assert f"canary source {_TENANT_B_SOURCE} is being removed" in err
    assert _still_valid(world, first.values())


def test_rejected_repair_of_a_later_tenant_refuses_before_any_revocation(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    """A later tenant's connection whose repair is refused stops the reset first.

    Every key of the first reset still holds, so a repair the stack keeps refusing cannot
    revoke the first tenant's keys on every rerun. Mutant killed: the command's check only
    refuses, which leaves the repair until after the first tenant's keys are revoked.
    """
    world.run(capsys)
    first = _secrets(world.written(), "keys")
    held = world.stack.held[(TENANT_B, "canary-project-b", _TENANT_B_SOURCE)]
    held.out = held.out.model_copy(update={"config": {**held.out.config, "fail_on_error": False}})
    world.stack.errors["put_connection"] = HarborPreconditionFailedError("the connection changed")

    code, err = world.run(capsys)

    assert code == 4
    assert f"canary source {_TENANT_B_SOURCE} changed while the reset put its settings back" in err
    assert _still_valid(world, first.values())


def test_unwritable_folder_of_a_later_tenant_refuses_before_any_key_is_revoked(
    world: _World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder the reset reaches after the first tenant is checked before it starts.

    Without the command's own check, the first tenant's keys would be revoked before the
    sink reaches the later tenant's folder. Mutant killed: the command's folder check
    removed.
    """
    world.run(capsys)
    first = _secrets(world.written(), "keys")
    folder = world.root / "docs" / CANARY_FOLDER / TENANT_B / _TENANT_B_SOURCE
    deny_creation(monkeypatch, folder)

    code, err = world.run(capsys)

    assert code == 6
    assert str(folder) in err
    assert _still_valid(world, first.values())


@pytest.mark.parametrize("key", ["employees", "extra"])
def test_same_key_in_a_foreign_project_blocks_reset(
    world: _World, capsys: pytest.CaptureFixture[str], key: str
) -> None:
    """Connection names are unique only inside a project, including removable extras."""
    world.stack.add_connection(TENANT_A, "unrelated", key)
    code, err = world.run(capsys)
    assert code == 2 and "foreign_source" in err
    assert (TENANT_A, "unrelated", key) in world.stack.held
    assert set(world.stack.operation_ids()) <= {"get_connection", "list_connections"}
    assert not world.keys_file.exists()


@pytest.mark.parametrize("blocker", ["foreign", "deleting"])
def test_later_blocker_prevents_earlier_repair(
    world: _World, capsys: pytest.CaptureFixture[str], blocker: str
) -> None:
    """All tenants pass the read checks before the first ETag repair."""
    world.stack.projects.add((TENANT_A, "canary-project-a"))
    drifted = world.stack.add_connection(TENANT_A, "canary-project-a", "employees")
    before = drifted.etag
    if blocker == "foreign":
        world.stack.add_connection(TENANT_B, "another", "rogue")
    else:
        world.stack.add_connection(TENANT_B, "canary-project-b", "tenantb").status = "deleting"
    code, _ = world.run(capsys)
    assert code == (2 if blocker == "foreign" else 4)
    assert drifted.etag == before
    assert "put_connection" not in world.stack.operation_ids()


def test_non_local_extra_cannot_be_purged(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Even a removable name must point to a local canary connection."""
    ref = (TENANT_A, "canary-internal-eng", "extra")
    world.stack.add_connection(*ref, source_type="confluence")
    code, err = world.run(capsys)
    assert code == 4 and "confluence" in err
    assert ref in world.stack.held
    assert set(world.stack.operation_ids()) <= {"get_connection", "list_connections"}
    assert not world.keys_file.exists()


def test_local_extra_is_removed_without_repair(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    """A local extra in its own project is eligible for removal even with stale settings."""
    ref = (TENANT_A, "canary-internal-eng", "extra")
    extra = world.stack.add_connection(*ref)
    before = extra.etag
    code, err = world.run(capsys)
    assert code == 0, err
    assert ref not in world.stack.held
    assert extra.etag == before
    assert world.stack.operation_ids().count("delete_connection") == 1


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX user IDs")
@pytest.mark.parametrize("missing", [KeyError, OSError], ids=["python-3.12", "python-3.13"])
def test_reset_by_a_user_with_no_name_runs_and_records_the_user_id(
    world: _World,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    missing: type[Exception],
) -> None:
    """A user ID without a passwd entry, as in some containers, can still reset.

    Its number stands in for the name on every operation and in the audit log. Mutants
    killed: the name read without a fallback by the operations' principal, or by the
    reset's operator; and only one Python version's exception caught.
    """

    def no_passwd_entry() -> NoReturn:
        raise missing("no passwd entry")

    monkeypatch.setattr("getpass.getuser", no_passwd_entry)

    code, err = world.run(capsys)

    assert code == 0, err
    user = f"cli:uid-{os.getuid()}"
    assert {call.args[0].principal.subject for call in world.stack.calls} == {user}
    assert f"system:bootstrap:canary-reset:{user}" in {
        entry.actor for entry in world.access.store.audit
    }


@pytest.mark.parametrize("status", ["queued", "running", "paused"])
def test_run_still_going_in_a_later_tenant_refuses_before_any_repair_or_revocation(
    world: _World, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    """An ingestion that has not ended stops the reset while every key holds.

    The stack refuses a second run of a connection, which the reset would only find out
    after the first tenant's keys are revoked. The message names the run and how to cancel
    it. Mutants killed: the check removed; a paused or queued run counted as ended; and
    the check made after the first tenant's connection is put back.
    """
    world.run(capsys)
    first = _secrets(world.written(), "keys")
    drifted = world.stack.held[(TENANT_A, "canary-project-a", "employees")]
    drifted.out = drifted.out.model_copy(update={"config": {}})
    before = drifted.etag
    later = world.stack.held[(TENANT_B, "canary-project-b", _TENANT_B_SOURCE)]
    run_id = world.stack.add_run(later, status)

    code, err = world.run(capsys)

    assert code == 4
    assert f"ingestion {run_id} of canary source {_TENANT_B_SOURCE} has not ended" in err
    assert f"harborrag ingestions cancel {run_id} --tenant {TENANT_B}" in err
    assert drifted.etag == before
    assert _still_valid(world, first.values())


def test_run_still_going_in_a_removable_source_refuses_before_any_revocation(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The stack refuses to remove a connection that is still ingesting, so it is checked too.

    Mutant killed: only the sources the corpus keeps are checked for a run.
    """
    world.run(capsys)
    first = _secrets(world.written(), "keys")
    extra = world.stack.add_connection(TENANT_A, "canary-internal-eng", "extra")
    run_id = world.stack.add_run(extra, "running")

    code, err = world.run(capsys)

    assert code == 4
    assert f"ingestion {run_id} of canary source extra has not ended" in err
    assert _still_valid(world, first.values())


@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled"])
def test_run_that_ended_does_not_stop_the_reset(
    world: _World, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    """Whatever way the last run ended, the next reset runs.

    Mutant killed: only a successful last run accepted, so one failed ingestion would
    block every later reset.
    """
    world.run(capsys)
    held = world.stack.held[(TENANT_B, "canary-project-b", _TENANT_B_SOURCE)]
    world.stack.add_run(held, status)

    code, err = world.run(capsys)

    assert code == 0, err
