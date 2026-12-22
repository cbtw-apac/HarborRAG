"""The operator's bootstrap and canary reset run on a migrated control database."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from harborrag_adapters.repositories.database.control_plane.migrations import run_migrations
from harborrag_core.contracts.errors import (
    CanaryRefusal,
    CanaryResetRefusedError,
    HarborAlreadyExistsError,
    HarborNotFoundError,
    HarborUnavailableError,
    HarborValidationError,
)
from harborrag_core.schemas.ids import ApiKeyId, TenantId
from harborrag_core.security.access_admin import IssuedKey
from harborrag_core.security.access_rules import Action
from harborrag_core.security.canary_corpus import CANARY_CORPUS
from harborrag_core.security.context import ScopeCoverage
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_core.testing.canary_sinks import InMemoryCanarySink
from harborrag_engine.security import (
    AccessRequest,
    BootstrapRequest,
    CanaryResetResult,
    CanaryResetTools,
)
from harborrag_runtime.composition.access import (
    AccessAdminResources,
    AccessResources,
    open_access_admin,
    open_access_resources,
)
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.security import access_operations

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "CANARY-TENANT-A"
OPERATOR = "ops@example.com"
_CLOSED_POSTGRES = "postgresql+asyncpg://canary:unused@127.0.0.1:1/never"
ACCESS_OPERATIONS_LOGGER = "harborrag.runtime.security.access_operations"
CLOSE_ERROR_TEXT = "pool said no at synthetic-host"
"""Message of a close error, which no log record may repeat."""
UNREVOKED_NOTE = "1 keys this canary reset issued could not be revoked; the next reset revokes them"


@pytest.fixture
def settings(tmp_path: Path) -> RuntimeSettings:
    """Dev settings on a freshly migrated SQLite control database."""
    dsn = f"sqlite+aiosqlite:///{tmp_path}/control.db"
    run_migrations(dsn)
    return RuntimeSettings(env="dev", control_db_url=dsn)


@pytest_asyncio.fixture
async def engine(settings: RuntimeSettings) -> AsyncIterator[AsyncEngine]:
    """A plain engine on the same database, to read what the operations wrote."""
    reading = create_async_engine(settings.control_db_url.get_secret_value())
    yield reading
    await reading.dispose()


def _request(
    *, email: str = "Admin.User@Example.com", operator: str = OPERATOR
) -> BootstrapRequest:
    return BootstrapRequest(
        tenant_id=TenantId(TENANT),
        email=email,
        display_name="Admin User",
        operator=operator,
        key_name="admin",
        lifetime=timedelta(days=1),
    )


async def _deliver_nowhere(issued: IssuedKey) -> None:
    """Accept the key and keep it nowhere, as the tests read it from the result."""


async def _audit_actions(engine: AsyncEngine) -> list[tuple[str, str]]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            sa.text("SELECT action, actor FROM acl_audit_log ORDER BY audit_id")
        )
        return [(row.action, row.actor) for row in rows]


@pytest.mark.asyncio
async def test_bootstrap_key_authenticates_as_tenant_admin(
    settings: RuntimeSettings, engine: AsyncEngine
) -> None:
    """Mutant killed: bootstrap grants the admin group less than the whole tenant."""
    result = await access_operations.bootstrap_admin(settings, _request(), deliver=_deliver_nowhere)

    resources = open_access_resources(settings)
    try:
        access = await resources.service.context_for_key(result.key.raw_key)
        context = await resources.service.check_request(access, AccessRequest(Action.MANAGE_ACCESS))
    finally:
        await resources.aclose()
    assert context.scope is not None and context.scope.coverage is ScopeCoverage.TENANT
    assert str(access.caller.tenant_id) == TENANT
    assert await _audit_actions(engine) == [("tenant.bootstrapped", f"system:bootstrap:{OPERATOR}")]


@pytest.mark.asyncio
async def test_second_bootstrap_of_a_tenant_is_refused_and_writes_nothing(
    settings: RuntimeSettings, engine: AsyncEngine
) -> None:
    """Mutant killed: a second bootstrap adds another admin to a tenant that has one."""
    await access_operations.bootstrap_admin(settings, _request(), deliver=_deliver_nowhere)
    before = await _audit_actions(engine)

    with pytest.raises(HarborAlreadyExistsError):
        await access_operations.bootstrap_admin(
            settings, _request(email="second@example.com"), deliver=_deliver_nowhere
        )

    assert await _audit_actions(engine) == before
    async with engine.connect() as connection:
        keys = (await connection.execute(sa.text("SELECT COUNT(*) FROM acl_api_keys"))).scalar_one()
    assert keys == 1


@pytest.mark.asyncio
async def test_invalid_request_is_refused_before_any_write(
    settings: RuntimeSettings, engine: AsyncEngine
) -> None:
    """An invalid request is refused before anything is written.

    Mutant killed: an over-long operator name reaches the 160-character audit column.
    """
    with pytest.raises(HarborValidationError):
        await access_operations.bootstrap_admin(
            settings, _request(operator="o" * 144), deliver=_deliver_nowhere
        )

    assert await _audit_actions(engine) == []


@pytest.mark.asyncio
async def test_failed_delivery_writes_nothing_and_a_retry_succeeds(
    settings: RuntimeSettings, engine: AsyncEngine
) -> None:
    """A failed delivery writes nothing, and the same request then succeeds.

    Mutant killed: the bootstrap commits before it delivers, so the retry is refused.
    """
    failure = OSError("disk full")

    async def refuse(issued: IssuedKey) -> None:
        raise failure

    with pytest.raises(OSError) as raised:
        await access_operations.bootstrap_admin(settings, _request(), deliver=refuse)

    assert raised.value is failure
    assert await _audit_actions(engine) == []
    await access_operations.bootstrap_admin(settings, _request(), deliver=_deliver_nowhere)


class _Opened:
    """Access resources or admin resources that record being started and closed.

    Args:
        name: What the stand-in replaces, recorded with each event.
        events: Shared list the events go to, in order.
        fail_start: Error ``start`` raises, or ``None``.
        fail_close: Error ``aclose`` raises once it has recorded the close, or ``None``.
    """

    def __init__(
        self,
        name: str,
        events: list[str],
        fail_start: Exception | None = None,
        fail_close: Exception | None = None,
    ) -> None:
        self.service = SimpleNamespace(forget_key=lambda key_id: None)
        self._name = name
        self._events = events
        self._fail_start = fail_start
        self._fail_close = fail_close

    async def start(self) -> None:
        """Record the start, then raise the error set for it."""
        self._events.append(f"{self._name}.start")
        if self._fail_start is not None:
            raise self._fail_start

    async def aclose(self) -> None:
        """Record the close, then raise the error set for it."""
        self._events.append(f"{self._name}.aclose")
        if self._fail_close is not None:
            raise self._fail_close


class _UnclosableAdmin:
    """Admin resources whose close raises once it has closed the real ones.

    Args:
        resources: The opened resources to act through and close.
    """

    def __init__(self, resources: AccessAdminResources) -> None:
        self.service = resources.service
        self._resources = resources

    async def aclose(self) -> None:
        """Close the real resources, then fail."""
        await self._resources.aclose()
        raise OSError(CLOSE_ERROR_TEXT)


@pytest.fixture
def admin_close_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make closing the admin store fail after each operation."""

    def open_admin(
        settings: RuntimeSettings, *, forget_key: Callable[[ApiKeyId], None]
    ) -> _UnclosableAdmin:
        return _UnclosableAdmin(open_access_admin(settings, forget_key=forget_key))

    monkeypatch.setattr(access_operations, "open_access_admin", open_admin)


@pytest.mark.asyncio
@pytest.mark.usefixtures("admin_close_fails")
async def test_a_committed_admin_key_is_returned_when_closing_the_store_fails(
    settings: RuntimeSettings, engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    """A bootstrap and a reissue that committed report their key, with a warning.

    Kills: the close error raised in place of the result, which reports a live, delivered key
    as a failure; the close error dropped without a trace; its message logged.
    """
    delivered: list[str] = []

    async def deliver(issued: IssuedKey) -> None:
        delivered.append(issued.key_id)

    with caplog.at_level(logging.WARNING, logger=ACCESS_OPERATIONS_LOGGER):
        created = await access_operations.bootstrap_admin(settings, _request(), deliver=deliver)
        reissued = await access_operations.reissue_admin_key(settings, _request(), deliver=deliver)

    assert delivered == [created.key.key_id, reissued.key_id]
    async with engine.connect() as connection:
        stored = (await connection.execute(sa.text("SELECT key_id FROM acl_api_keys"))).scalars()
        assert set(stored) == set(delivered)
    logged = [r.error_type for r in caplog.records if r.name == ACCESS_OPERATIONS_LOGGER]
    assert logged == ["OSError", "OSError"]
    assert CLOSE_ERROR_TEXT not in caplog.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("admin_close_fails")
async def test_a_refused_admin_key_stays_refused_when_closing_the_store_fails_too(
    settings: RuntimeSettings, engine: AsyncEngine
) -> None:
    """Kills: the close error raised in place of the refusal, or a failure reported as success."""
    undelivered = OSError("disk full")

    async def refuse(issued: IssuedKey) -> None:
        raise undelivered

    with pytest.raises(OSError) as raised:
        await access_operations.bootstrap_admin(settings, _request(), deliver=refuse)
    assert raised.value is undelivered
    with pytest.raises(HarborNotFoundError):
        await access_operations.reissue_admin_key(settings, _request(), deliver=_deliver_nowhere)

    assert await _audit_actions(engine) == []


def _unmigrated(tmp_path: Path) -> RuntimeSettings:
    """Return dev settings on a SQLite file, which opening the services never reads."""
    return RuntimeSettings(env="dev", control_db_url=f"sqlite+aiosqlite:///{tmp_path}/unused.db")


def _refusing_open(opened: list[str]) -> Callable[..., object]:
    def refuse(*args: object, **kwargs: object) -> object:
        opened.append("opened")
        raise AssertionError("the guard must refuse before anything is opened")

    return refuse


@pytest.mark.parametrize(
    ("env", "tenants", "reason"),
    [
        pytest.param("staging", None, CanaryRefusal.NOT_DEV, id="staging"),
        pytest.param("dev", ["DEFAULT"], CanaryRefusal.NOT_A_TEST_TENANT, id="default-tenant"),
        pytest.param("dev", ["CANARY-NOPE"], CanaryRefusal.NOT_A_TEST_TENANT, id="unknown-tenant"),
    ],
)
@pytest.mark.asyncio
async def test_reset_canary_refuses_outside_dev_before_opening_any_resource(
    monkeypatch: pytest.MonkeyPatch,
    env: Literal["dev", "staging"],
    tenants: list[str] | None,
    reason: CanaryRefusal,
) -> None:
    """Mutant killed: the guard runs after the access or admin resources are opened."""
    opened: list[str] = []
    monkeypatch.setattr(access_operations, "open_access_resources", _refusing_open(opened))
    monkeypatch.setattr(access_operations, "open_access_admin", _refusing_open(opened))
    settings = RuntimeSettings(
        env=env, control_db_url=_CLOSED_POSTGRES, secrets_encryption_key="k" * 44
    )

    with pytest.raises(CanaryResetRefusedError) as refused:
        await access_operations.reset_canary(
            settings, InMemoryCanarySink(InMemoryAccessStore()), operator=OPERATOR, tenants=tenants
        )

    assert refused.value.reason is reason
    assert opened == []


@pytest.mark.parametrize(
    ("failing", "events"),
    [
        pytest.param("start", ["access.start", "access.aclose"], id="start"),
        pytest.param("open_admin", ["access.start", "access.aclose"], id="open-admin"),
        pytest.param("reset", ["access.start", "admin.aclose", "access.aclose"], id="reset"),
    ],
)
@pytest.mark.asyncio
async def test_reset_canary_closes_resources_when_the_reset_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failing: str, events: list[str]
) -> None:
    """A failure at any step closes every resource opened before it.

    Mutant killed: a failed start, admin open or reset leaves an opened engine unclosed.
    """
    failure = RuntimeError("store down")
    seen: list[str] = []
    access = _Opened("access", seen, failure if failing == "start" else None)

    def open_admin(settings: RuntimeSettings, *, forget_key: Callable[[ApiKeyId], None]) -> object:
        if failing == "open_admin":
            raise failure
        return _Opened("admin", seen)

    async def reset(tools: CanaryResetTools, **kwargs: object) -> CanaryResetResult:
        raise failure

    monkeypatch.setattr(access_operations, "open_access_resources", lambda settings: access)
    monkeypatch.setattr(access_operations, "open_access_admin", open_admin)
    monkeypatch.setattr(access_operations, "reset_canary_corpus", reset)

    with pytest.raises(RuntimeError) as raised:
        await access_operations.reset_canary(
            _unmigrated(tmp_path), InMemoryCanarySink(InMemoryAccessStore()), operator=OPERATOR
        )

    assert raised.value is failure
    assert seen == events


def _opened_pair(
    monkeypatch: pytest.MonkeyPatch,
    seen: list[str],
    *,
    admin_close: Exception | None,
    access_close: Exception | None,
) -> None:
    """Put stand-ins in place of both resources, each failing its close as given."""
    access = _Opened("access", seen, fail_close=access_close)
    admin = _Opened("admin", seen, fail_close=admin_close)
    monkeypatch.setattr(access_operations, "open_access_resources", lambda settings: access)
    monkeypatch.setattr(access_operations, "open_access_admin", lambda settings, **_: admin)


@pytest.mark.asyncio
async def test_reset_canary_returns_its_result_when_closing_fails_after_it_succeeded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A close error after a reset that succeeded keeps the reset's result.

    Both resources are still closed, and each close error is named by its type in the
    outcome and in the log, never by its message. Mutants killed: a close error raised in
    place of the result, which loses the keys while they are live; a close error that
    stops the other resource's close; the close error's message logged.
    """
    seen: list[str] = []
    _opened_pair(
        monkeypatch,
        seen,
        admin_close=OSError(CLOSE_ERROR_TEXT),
        access_close=RuntimeError(CLOSE_ERROR_TEXT),
    )

    async def reset(tools: CanaryResetTools, **kwargs: object) -> object:
        return "result"

    monkeypatch.setattr(access_operations, "reset_canary_corpus", reset)

    with caplog.at_level(logging.WARNING, logger=ACCESS_OPERATIONS_LOGGER):
        outcome = await access_operations.reset_canary(
            _unmigrated(tmp_path), InMemoryCanarySink(InMemoryAccessStore()), operator=OPERATOR
        )

    assert (outcome.result, outcome.unclosed) == ("result", ("OSError", "RuntimeError"))
    assert seen == ["access.start", "admin.aclose", "access.aclose"]
    logged = [r.error_type for r in caplog.records if r.name == ACCESS_OPERATIONS_LOGGER]
    assert logged == ["OSError", "RuntimeError"]
    assert CLOSE_ERROR_TEXT not in caplog.text


@pytest.mark.asyncio
async def test_reset_canary_keeps_a_failed_resets_error_and_notes_when_closing_fails_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A close error while a failed reset unwinds is noted on the reset's own error.

    The reset's error is the one raised, with the engine's note on keys it could not
    revoke still first. Mutants killed: the close error raised in place of the reset's
    error, which loses the failing source key and the note; the close error dropped
    without a note.
    """
    failure = HarborUnavailableError("ingestion of canary source tech failed")
    failure.add_note(UNREVOKED_NOTE)
    seen: list[str] = []
    _opened_pair(monkeypatch, seen, admin_close=OSError(CLOSE_ERROR_TEXT), access_close=None)

    async def reset(tools: CanaryResetTools, **kwargs: object) -> CanaryResetResult:
        raise failure

    monkeypatch.setattr(access_operations, "reset_canary_corpus", reset)

    with pytest.raises(HarborUnavailableError) as raised:
        await access_operations.reset_canary(
            _unmigrated(tmp_path), InMemoryCanarySink(InMemoryAccessStore()), operator=OPERATOR
        )

    assert raised.value is failure
    assert failure.__notes__ == [UNREVOKED_NOTE, "closing the access stores also failed (OSError)"]
    assert seen == ["access.start", "admin.aclose", "access.aclose"]


@pytest.mark.asyncio
async def test_reset_canary_acts_through_the_opened_services_with_their_key_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The reset gets both services, the sink and every corpus tenant, as the operator.

    Mutant killed: the admin service drops revoked keys from no cache, so a key the reset
    revokes keeps answering in the access service it resolved through.
    """
    calls: list[tuple[CanaryResetTools, dict[str, object]]] = []
    forgets: list[Callable[[ApiKeyId], None]] = []
    opened: list[AccessResources | AccessAdminResources] = []

    def open_access(settings: RuntimeSettings) -> AccessResources:
        opened.append(open_access_resources(settings))
        return opened[-1]

    def open_admin(
        settings: RuntimeSettings, *, forget_key: Callable[[ApiKeyId], None]
    ) -> AccessAdminResources:
        forgets.append(forget_key)
        opened.append(open_access_admin(settings, forget_key=forget_key))
        return opened[-1]

    async def reset(tools: CanaryResetTools, **kwargs: object) -> object:
        calls.append((tools, kwargs))
        return "result"

    monkeypatch.setattr(access_operations, "open_access_resources", open_access)
    monkeypatch.setattr(access_operations, "open_access_admin", open_admin)
    monkeypatch.setattr(access_operations, "reset_canary_corpus", reset)
    sink = InMemoryCanarySink(InMemoryAccessStore())

    outcome = await access_operations.reset_canary(_unmigrated(tmp_path), sink, operator=OPERATOR)

    [(tools, kwargs)] = calls
    access, admin = opened
    assert (outcome.result, outcome.unclosed) == ("result", ())
    assert (tools.access, tools.admin, tools.sink) == (access.service, admin.service, sink)
    assert forgets == [access.service.forget_key]
    assert kwargs == {
        "environment": "dev",
        "operator": OPERATOR,
        "tenants": tuple(tenant.tenant_id for tenant in CANARY_CORPUS.tenants),
    }


@pytest.mark.asyncio
async def test_open_access_admin_writes_through_the_owner_login(
    settings: RuntimeSettings,
) -> None:
    """The admin service writes through the control database's owner login.

    Its read-only twin exists only on PostgreSQL.
    """
    seen: list[str] = []
    resources = open_access_admin(settings, forget_key=lambda key_id: seen.append(str(key_id)))
    try:
        result = await resources.service.bootstrap_admin(_request(), deliver=_deliver_nowhere)
    finally:
        await resources.aclose()

    assert result.key.key_id and seen == []
