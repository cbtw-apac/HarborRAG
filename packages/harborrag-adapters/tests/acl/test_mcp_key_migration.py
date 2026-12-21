"""Migration 0055 moves each MCP key into ``acl_api_keys`` under a service group of its owner."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.mcp_api_keys import SqlApiKeyReader
from harborrag_adapters.repositories.database.control_plane.migrations import _build_config
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
    create_access_engine,
)
from harborrag_core.contracts.errors import HarborAuthError
from harborrag_core.schemas.ids import GroupId, TenantId
from harborrag_core.security.access_admin import AuditAction
from harborrag_core.security.access_rules import Action
from harborrag_core.security.api_keys import NewKey, generate_key
from harborrag_core.security.context import AccessContext, ScopeCoverage
from harborrag_core.security.grants import Caller, CallerAccess, CallerKind, GrantRole
from harborrag_engine.security import (
    AccessRequest,
    AccessService,
    AccessServiceOptions,
    ApiKeyVerificationService,
    VerifiedKey,
)

from .conftest import SQL_WORLD_BACKENDS
from .sync_database import SyncDatabase
from .test_access_backfill_migration import _insert

pytestmark = [
    pytest.mark.acl,
    pytest.mark.filterwarnings(
        "ignore:Skipped unsupported reflection of expression-based index:sqlalchemy.exc.SAWarning"
    ),
]

REVISION = "0055"
PREVIOUS_REVISION = "0054"
MIGRATION_ACTOR = "system:migration:0055"
DEFAULT = TenantId("CANARY-DEFAULT")
LATE = TenantId("CANARY-LATE")
NOW = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
LOOKUP_TIMEOUT = timedelta(seconds=5)
ALEX = "user-alex"
BOT = "svc-bot"
ALEX_GROUP_ID = "grp_120ca864b22c59536a9066adae8c8d0e"
ALEX_GRANT_ID = "gnt_a4519d37274da3dda8fa73b91f309906"
BOT_GROUP_ID = "grp_59e5155551a6a761cbdd614a7ae0bc64"
BOT_GRANT_ID = "gnt_2cda5528d6ac0d669bb9f6a08112b0d3"
LATE_ALEX_GROUP_ID = "grp_22d7b8826b32c484e30dee982c4a05eb"
OWNER_CHECK = "ck_acl_api_keys_legacy_owner_no_colon"
COLON_OWNERS = ("user:usr_0123456789abcdef0123456789abcdef", "group:grp_0123456789abcdef")
KEY_COLUMNS = (
    "key_id, tenant_id, name, secret_hash, environment, created_at, created_by, expires_at, "
    "revoked_at, revoked_by, revocation_reason"
)
ACCESS_TABLES = ("tenants", "acl_groups", "acl_grants", "acl_api_keys", "acl_audit_log")
AUDIT_COLUMNS = (
    "tenant_id",
    "actor",
    "actor_key_id",
    "action",
    "target_kind",
    "target_id",
    "details",
)

_Migrated = tuple[SyncDatabase, Config]
"""A database at 0054 and the Alembic config that migrates it."""


@pytest.fixture(params=SQL_WORLD_BACKENDS)
def previous_database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Migrated]:
    """Yield a SQLite or a PostgreSQL database at 0054 with its Alembic config.

    The PostgreSQL database is a new empty one, migrated from nothing, because the
    shared template already sits at head.
    """
    if request.param == "sqlite":
        url = sa.make_url(f"sqlite+aiosqlite:///{tmp_path / 'control.db'}")
    else:
        url = request.getfixturevalue("empty_database_url")
    database = SyncDatabase(url)
    config = _build_config(database.dsn)
    command.upgrade(config, PREVIOUS_REVISION)
    try:
        yield database, config
    finally:
        database.close()


def _mcp_key(key: NewKey, owner: str, **columns: object) -> dict[str, object]:
    """Return an ``mcp_api_keys`` row of ``key`` in ``DEFAULT``, issued a day before ``NOW``."""
    return {
        "key_id": key.key_id,
        "tenant_id": DEFAULT,
        "owner": owner,
        "name": f"{owner}-key",
        "secret_hash": key.secret_hash,
        "environment": "dev",
        "created_at": NOW - timedelta(days=1),
        "created_by": "ops@example.com",
        "expires_at": NOW + timedelta(days=30),
        **columns,
    }


def _query(database: SyncDatabase, statement: str) -> list[tuple[object, ...]]:
    """Return the rows ``statement`` selects."""
    return database.execute(statement)


def _revision(database: SyncDatabase) -> object:
    """Return the revision the database is stamped at."""
    ((version,),) = _query(database, "SELECT version_num FROM alembic_version")
    return version


def _key_columns(database: SyncDatabase, table: str) -> dict[object, tuple[object, ...]]:
    """Return the columns both key tables share, by key ID."""
    return {row[0]: row for row in _query(database, f"SELECT {KEY_COLUMNS} FROM {table}")}


def _snapshot(database: SyncDatabase) -> dict[str, list[tuple[object, ...]]]:
    """Return every row of the tenants and access tables, each in primary key order."""
    return {table: _query(database, f"SELECT * FROM {table} ORDER BY 1") for table in ACCESS_TABLES}


def _update_key(database: SyncDatabase, key_id: object, **values: object) -> None:
    """Set ``values`` on one ``acl_api_keys`` row, as an admin change after 0055 would."""
    table = database.reflect(["acl_api_keys"]).tables["acl_api_keys"]
    database.execute(sa.update(table).where(table.c.key_id == key_id).values(**values))


def _audit_rows(database: SyncDatabase) -> list[tuple[object, ...]]:
    """Return the audit rows without their ID and time, oldest first, details as dicts."""
    table = database.reflect(["acl_audit_log"]).tables["acl_audit_log"]
    columns = [table.c[name] for name in AUDIT_COLUMNS]
    return database.execute(sa.select(*columns).order_by(table.c.audit_id))


def _audit_order(row: tuple[object, ...]) -> tuple[str, str]:
    """Order audit rows by action, then target."""
    return str(row[3]), str(row[5])


def _key_table_schema(database: SyncDatabase) -> dict[str, list[str]]:
    """Return the columns, checks, foreign keys and indexes of ``acl_api_keys`` by name."""

    def read(inspector: sa.Inspector) -> dict[str, list[str]]:
        return {
            "columns": sorted(
                f"{column['name']} {column['type']} {column['nullable']}"
                for column in inspector.get_columns("acl_api_keys")
            ),
            "checks": sorted(
                str(check["name"]) for check in inspector.get_check_constraints("acl_api_keys")
            ),
            "foreign_keys": sorted(
                str(key["name"]) for key in inspector.get_foreign_keys("acl_api_keys")
            ),
            "indexes": sorted(
                str(index["name"]) for index in inspector.get_indexes("acl_api_keys")
            ),
        }

    return database.inspect(read)


async def _verified_key(dsn: str, raw_key: str) -> VerifiedKey | None:
    """Verify ``raw_key`` at ``NOW`` through the key reader, as the MCP server and API do."""
    engine = create_control_plane_engine(dsn)
    try:
        reader = SqlApiKeyReader(create_session_factory(engine))
        service = ApiKeyVerificationService(reader, environment="dev", clock=lambda: NOW)
        return await service.verify_key(raw_key)
    finally:
        await engine.dispose()


async def _search_access(dsn: str, raw_key: str) -> tuple[CallerAccess, AccessContext]:
    """Resolve ``raw_key`` over the SQL reader at ``NOW``, then check a search with it."""
    engine = create_access_engine(dsn, lookup_timeout=LOOKUP_TIMEOUT)
    try:
        service = AccessService(
            SqlPermissionReader(engine, timeout=LOOKUP_TIMEOUT),
            AccessServiceOptions(environment="dev"),
            clock=lambda: NOW,
        )
        access = await service.context_for_key(raw_key)
        return access, await service.check_request(access, AccessRequest(Action.SEARCH))
    finally:
        await engine.dispose()


def _expected_grant(grant_id: str, group_id: str) -> tuple[object, ...]:
    """Return the tenant-wide reader grant 0055 gives ``group_id`` in ``DEFAULT``."""
    return (grant_id, group_id, DEFAULT, None, None, False, GrantRole.READER.value, MIGRATION_ACTOR)


def test_key_moves_with_same_hash_into_its_owner_group(previous_database: _Migrated) -> None:
    """Each key keeps every column; each owner gets one group with a tenant reader grant.

    Kills the mutants: group or grant IDs derived from other inputs, a
    key column copied wrong or left out, a key given a user owner, and a grant on
    another target or with another role.
    """
    database, config = previous_database
    alex_keys = [_mcp_key(generate_key("dev"), ALEX, name=name) for name in ("laptop", "ci")]
    bot_key = _mcp_key(generate_key("dev"), BOT, name="ingest-bot")
    _insert(database, "mcp_api_keys", [*alex_keys, bot_key])
    source_columns = _key_columns(database, "mcp_api_keys")

    command.upgrade(config, REVISION)

    assert _query(
        database, "SELECT group_id, tenant_id, name, created_by FROM acl_groups ORDER BY name"
    ) == [
        (BOT_GROUP_ID, DEFAULT, "mcp-svc-bot", MIGRATION_ACTOR),
        (ALEX_GROUP_ID, DEFAULT, "mcp-user-alex", MIGRATION_ACTOR),
    ]
    assert _key_columns(database, "acl_api_keys") == source_columns
    assert sorted(_query(database, "SELECT key_id, group_id, user_id FROM acl_api_keys")) == sorted(
        [
            (alex_keys[0]["key_id"], ALEX_GROUP_ID, None),
            (alex_keys[1]["key_id"], ALEX_GROUP_ID, None),
            (bot_key["key_id"], BOT_GROUP_ID, None),
        ]
    )
    assert _query(
        database,
        "SELECT grant_id, group_id, tenant_id, project_id, source_id, all_tenants, role, "
        "created_by FROM acl_grants ORDER BY grant_id",
    ) == [
        _expected_grant(BOT_GRANT_ID, BOT_GROUP_ID),
        _expected_grant(ALEX_GRANT_ID, ALEX_GROUP_ID),
    ]


def test_migrated_raw_key_still_verifies_and_reaches_its_tenant(
    previous_database: _Migrated,
) -> None:
    """A raw key issued before 0055 still verifies as its old owner and searches its tenant.

    Covers the key verifier of the MCP server and the API, and the access
    service, which acts for the key's owner group. Kills the mutants: the hash
    recomputed, and the key ID changed, either of which leaves the raw key unknown; and
    ``legacy_owner`` ignored by the verifier, which answers ``group:<id>``.
    """
    database, config = previous_database
    issued = generate_key("dev")
    _insert(database, "mcp_api_keys", [_mcp_key(issued, BOT)])

    command.upgrade(config, REVISION)
    verified = asyncio.run(_verified_key(database.dsn, issued.raw_key))
    access, context = asyncio.run(_search_access(database.dsn, issued.raw_key))

    assert verified is not None
    assert (verified.key_id, verified.tenant_id, verified.owner) == (issued.key_id, DEFAULT, BOT)
    assert access.caller == Caller(CallerKind.SERVICE, GroupId(BOT_GROUP_ID), DEFAULT)
    assert access.key_id == issued.key_id
    assert context.scope is not None
    assert (context.scope.tenant_id, context.scope.coverage) == (DEFAULT, ScopeCoverage.TENANT)


def test_revoked_and_expired_keys_keep_their_state(previous_database: _Migrated) -> None:
    """Revoked and expired keys move as they are, and their raw keys stay refused.

    Kills the mutants: only active keys copied, and the revocation or the expiry left
    out of the copy.
    """
    database, config = previous_database
    revoked, expired = generate_key("dev"), generate_key("dev")
    _insert(
        database,
        "mcp_api_keys",
        [
            _mcp_key(
                revoked,
                ALEX,
                name="old-laptop",
                revoked_at=NOW - timedelta(hours=1),
                revoked_by="ops@example.com",
                revocation_reason="device lost",
            ),
            _mcp_key(
                expired,
                ALEX,
                name="trial",
                created_at=NOW - timedelta(days=40),
                expires_at=NOW - timedelta(days=10),
            ),
        ],
    )
    source_columns = _key_columns(database, "mcp_api_keys")

    command.upgrade(config, REVISION)

    assert _key_columns(database, "acl_api_keys") == source_columns
    for issued in (revoked, expired):
        with pytest.raises(HarborAuthError):
            asyncio.run(_search_access(database.dsn, issued.raw_key))


def test_key_for_tenant_created_after_0054_migrates(previous_database: _Migrated) -> None:
    """A key issued at 0054 for a tenant 0054 never filled gets its ``tenants`` row first.

    Kills the mutant that drops the tenants fill. PostgreSQL then refuses the group on
    ``fk_acl_groups_tenant``; SQLite, which migrates without foreign keys, keeps a group
    without a tenant, which stops the API start-up later.
    """
    database, config = previous_database
    _insert(database, "mcp_api_keys", [_mcp_key(generate_key("dev"), ALEX, tenant_id=LATE)])
    tenants_before = _query(database, "SELECT tenant_id FROM tenants")

    command.upgrade(config, REVISION)

    assert tenants_before == []
    assert _query(database, "SELECT tenant_id FROM tenants") == [(LATE,)]
    assert _query(database, "SELECT group_id, tenant_id FROM acl_groups") == [
        (LATE_ALEX_GROUP_ID, LATE)
    ]


def test_migrated_keys_keep_their_legacy_owner(previous_database: _Migrated) -> None:
    """Kills the mutants: ``legacy_owner`` left empty, or filled with the group."""
    database, config = previous_database
    alex_key = _mcp_key(generate_key("dev"), ALEX)
    bot_key = _mcp_key(generate_key("dev"), BOT)
    _insert(database, "mcp_api_keys", [alex_key, bot_key])

    command.upgrade(config, REVISION)

    assert dict(_query(database, "SELECT key_id, legacy_owner FROM acl_api_keys")) == {
        alex_key["key_id"]: ALEX,
        bot_key["key_id"]: BOT,
    }


@pytest.mark.parametrize("owner", COLON_OWNERS)
def test_a_legacy_owner_with_a_colon_is_refused(previous_database: _Migrated, owner: str) -> None:
    """A moved key's old owner can never become a ``user:`` or ``group:`` principal.

    A plain old owner can still be written. Kills the mutants: the check left out of
    0055, so a hand-written ``user:<id>`` makes the key act as that user; and a check on
    the ``user:`` prefix only, which lets ``group:<id>`` through.
    """
    database, config = previous_database
    key = _mcp_key(generate_key("dev"), ALEX)
    _insert(database, "mcp_api_keys", [key])
    command.upgrade(config, REVISION)

    with pytest.raises(IntegrityError, match=OWNER_CHECK):
        _update_key(database, key["key_id"], legacy_owner=owner)
    _update_key(database, key["key_id"], legacy_owner=BOT)

    assert _query(database, "SELECT legacy_owner FROM acl_api_keys") == [(BOT,)]


@pytest.mark.parametrize("previous_database", ["sqlite"], indirect=True)
def test_a_colon_behind_a_nul_is_refused_too(previous_database: _Migrated) -> None:
    """SQLite's ``LIKE`` stops at a NUL, which PostgreSQL cannot store.

    Mutant killed: the check written with ``LIKE``, which lets the owner through.
    """
    database, config = previous_database
    key = _mcp_key(generate_key("dev"), ALEX)
    _insert(database, "mcp_api_keys", [key])
    command.upgrade(config, REVISION)

    with pytest.raises(IntegrityError, match=OWNER_CHECK):
        _update_key(database, key["key_id"], legacy_owner="svc-bot\x00:tail")


def test_an_mcp_owner_with_a_colon_stops_the_upgrade(previous_database: _Migrated) -> None:
    """A key whose old owner holds a colon stops 0055, which leaves the database at 0054.

    Kills the mutant: the check left out of 0055, which moves the key in as an owner that
    reads as ``user:<id>``.
    """
    database, config = previous_database
    _insert(database, "mcp_api_keys", [_mcp_key(generate_key("dev"), COLON_OWNERS[0])])

    with pytest.raises(IntegrityError, match=OWNER_CHECK):
        command.upgrade(config, REVISION)

    assert _revision(database) == PREVIOUS_REVISION


def test_long_owner_gets_a_group_name_of_128_characters(previous_database: _Migrated) -> None:
    """The name is cut and ends in a digest of the owner, the same on every run.

    Kills the mutant that keeps ``mcp-`` plus a 128-character owner: PostgreSQL refuses a
    132-character name, and SQLite stores it.
    """
    database, config = previous_database
    owner = "svc-" + "x" * 124
    _insert(database, "mcp_api_keys", [_mcp_key(generate_key("dev"), owner, name="long-owner")])

    command.upgrade(config, REVISION)

    digest = hashlib.sha256(owner.encode()).hexdigest()[:8]
    ((name,),) = _query(database, "SELECT name FROM acl_groups")
    assert name == f"mcp-{owner}"[:119] + f"-{digest}"
    assert len(str(name)) == 128


def test_group_name_held_by_another_group_stops_the_upgrade(previous_database: _Migrated) -> None:
    """An admin's group already named ``mcp-user-alex`` stops 0055, and the error names it.

    No key moves and the database stays at 0054. Kills the mutant that drops the clash
    check, which leaves a unique-key error that names neither the tenant nor the group.
    """
    database, config = previous_database
    _insert(database, "tenants", [{"tenant_id": DEFAULT, "created_at": NOW}])
    _insert(
        database,
        "acl_groups",
        [
            {
                "group_id": "grp_admin_made",
                "tenant_id": DEFAULT,
                "name": f"mcp-{ALEX}",
                "created_at": NOW,
                "created_by": "user:usr_admin",
            }
        ],
    )
    _insert(database, "mcp_api_keys", [_mcp_key(generate_key("dev"), ALEX)])

    with pytest.raises(RuntimeError) as refused:
        command.upgrade(config, REVISION)

    for named in (DEFAULT, f"'mcp-{ALEX}'", "grp_admin_made"):
        assert named in str(refused.value)
    assert _revision(database) == PREVIOUS_REVISION
    assert _query(database, "SELECT count(*) FROM acl_api_keys") == [(0,)]


def test_rerun_inserts_nothing_and_writes_no_audit_row(previous_database: _Migrated) -> None:
    """Upgrading again from a stamp of 0054 changes no row.

    Kills the mutants: audit rows written unconditionally, ``legacy_owner`` added
    unconditionally (a second add fails), and an insert without its absent-ID check.
    """
    database, config = previous_database
    _insert(
        database,
        "mcp_api_keys",
        [_mcp_key(generate_key("dev"), ALEX), _mcp_key(generate_key("dev"), BOT)],
    )
    command.upgrade(config, REVISION)
    before = _snapshot(database)

    database.execute(f"UPDATE alembic_version SET version_num = '{PREVIOUS_REVISION}'")
    command.upgrade(config, REVISION)

    assert _snapshot(database) == before
    assert len(before["acl_audit_log"]) == 6
    assert _revision(database) == REVISION


def test_audit_rows_name_system_migration_actor_and_ids_only(
    previous_database: _Migrated,
) -> None:
    """One audit row for each group, grant and key the run created, with IDs only.

    The actions are the ones the admin store writes. Kills the mutants: an audit row
    missing for any of the three, another actor, and details that carry the old owner,
    the key name or the secret hash.
    """
    database, config = previous_database
    alex_key = _mcp_key(generate_key("dev"), ALEX, name="laptop")
    bot_key = _mcp_key(generate_key("dev"), BOT, name="ingest-bot")
    _insert(database, "mcp_api_keys", [alex_key, bot_key])

    command.upgrade(config, REVISION)

    rows = _audit_rows(database)
    by_migration = (DEFAULT, MIGRATION_ACTOR, None)
    expected = [
        (*by_migration, AuditAction.GROUP_CREATED.value, "group", ALEX_GROUP_ID, {}),
        (*by_migration, AuditAction.GROUP_CREATED.value, "group", BOT_GROUP_ID, {}),
        *(
            (
                *by_migration,
                AuditAction.GRANT_ADDED.value,
                "grant",
                grant_id,
                {
                    "group_id": group_id,
                    "project_id": None,
                    "source_id": None,
                    "role": GrantRole.READER.value,
                },
            )
            for grant_id, group_id in ((ALEX_GRANT_ID, ALEX_GROUP_ID), (BOT_GRANT_ID, BOT_GROUP_ID))
        ),
        *(
            (*by_migration, AuditAction.KEY_ISSUED.value, "key", key["key_id"], {"owner": owner})
            for key, owner in (
                (alex_key, f"group:{ALEX_GROUP_ID}"),
                (bot_key, f"group:{BOT_GROUP_ID}"),
            )
        ),
    ]
    assert sorted(rows, key=_audit_order) == sorted(expected, key=_audit_order)
    logged = repr(rows)
    for private in (
        ALEX,
        BOT,
        "laptop",
        "ingest-bot",
        alex_key["secret_hash"],
        bot_key["secret_hash"],
    ):
        assert str(private) not in logged


def test_downgrade_carries_revocations_back_to_mcp_api_keys(previous_database: _Migrated) -> None:
    """A key revoked or cut short after 0055 stays so in ``mcp_api_keys`` after a rollback.

    An MCP row revoked before 0055 keeps its own revocation, and one whose access-table
    expiry is later keeps its own, earlier expiry. Kills the mutants: no copy-back, which
    makes a revoked key valid again after a rollback; a copy-back that overwrites an
    earlier MCP revocation; the later of the two expiries kept; and the expiry copied
    back whatever its value, which extends an MCP key on rollback.
    """
    database, config = previous_database
    revoke_later, shorten_later, extend_later, revoked_before, untouched = (
        generate_key("dev") for _ in range(5)
    )
    _insert(
        database,
        "mcp_api_keys",
        [
            _mcp_key(revoke_later, ALEX, name="laptop"),
            _mcp_key(shorten_later, ALEX, name="ci"),
            _mcp_key(extend_later, ALEX, name="tablet"),
            _mcp_key(
                revoked_before,
                BOT,
                name="bot-old",
                revoked_at=NOW - timedelta(hours=2),
                revoked_by="ops@example.com",
                revocation_reason="rotated",
            ),
            _mcp_key(untouched, BOT, name="bot"),
        ],
    )
    command.upgrade(config, REVISION)
    _update_key(
        database,
        revoke_later.key_id,
        revoked_at=NOW,
        revoked_by="admin@example.com",
        revocation_reason="left the team",
    )
    _update_key(database, shorten_later.key_id, expires_at=NOW + timedelta(days=2))
    _update_key(database, extend_later.key_id, expires_at=NOW + timedelta(days=60))
    _update_key(
        database,
        revoked_before.key_id,
        revoked_at=NOW,
        revoked_by="admin@example.com",
        revocation_reason="cleanup",
    )
    access_keys = _key_columns(database, "acl_api_keys")
    mcp_keys = _key_columns(database, "mcp_api_keys")

    command.downgrade(config, PREVIOUS_REVISION)

    assert _key_columns(database, "mcp_api_keys") == {
        revoke_later.key_id: access_keys[revoke_later.key_id],
        shorten_later.key_id: access_keys[shorten_later.key_id],
        extend_later.key_id: mcp_keys[extend_later.key_id],
        revoked_before.key_id: mcp_keys[revoked_before.key_id],
        untouched.key_id: mcp_keys[untouched.key_id],
    }
    for changed in (revoke_later, shorten_later, extend_later):
        assert access_keys[changed.key_id] != mcp_keys[changed.key_id]
    assert _query(
        database,
        "SELECT (SELECT count(*) FROM acl_api_keys), (SELECT count(*) FROM acl_groups), "
        "(SELECT count(*) FROM acl_grants)",
    ) == [(0, 0, 0)]
    columns = _key_table_schema(database)["columns"]
    assert not [column for column in columns if column.startswith("legacy_owner ")]
    assert _revision(database) == PREVIOUS_REVISION


def test_downgrade_keeps_audit_rows(previous_database: _Migrated) -> None:
    """Kills the mutant that deletes the migration's audit rows; the triggers refuse it."""
    database, config = previous_database
    _insert(database, "mcp_api_keys", [_mcp_key(generate_key("dev"), ALEX)])
    command.upgrade(config, REVISION)
    audit = _query(database, "SELECT * FROM acl_audit_log ORDER BY audit_id")

    command.downgrade(config, PREVIOUS_REVISION)

    assert len(audit) == 3
    assert _query(database, "SELECT * FROM acl_audit_log ORDER BY audit_id") == audit


def test_downgrade_stops_while_another_key_names_a_migrated_group(
    previous_database: _Migrated,
) -> None:
    """A key an admin issued to a migrated group stops the downgrade before any change.

    PostgreSQL would refuse the group's delete anyway, but SQLite migrates without
    foreign keys. Kills the mutant that drops the check, which on SQLite deletes the
    group from under the admin's key.
    """
    database, config = previous_database
    _insert(database, "mcp_api_keys", [_mcp_key(generate_key("dev"), ALEX)])
    command.upgrade(config, REVISION)
    admin_key = generate_key("dev")
    _insert(
        database,
        "acl_api_keys",
        [
            {
                "key_id": admin_key.key_id,
                "tenant_id": DEFAULT,
                "group_id": ALEX_GROUP_ID,
                "name": "admin-issued",
                "secret_hash": admin_key.secret_hash,
                "environment": "dev",
                "created_at": NOW,
                "created_by": "user:usr_admin",
                "expires_at": NOW + timedelta(days=7),
            }
        ],
    )
    before = _snapshot(database)

    with pytest.raises(RuntimeError, match="cannot be downgraded"):
        command.downgrade(config, PREVIOUS_REVISION)

    assert _snapshot(database) == before
    assert _revision(database) == REVISION


def test_upgrade_downgrade_upgrade_restores_the_key_table_and_leaves_no_drift(
    previous_database: _Migrated,
) -> None:
    """The downgrade gives back the 0054 key table, and head matches the models.

    Kills the mutants: a SQLite downgrade whose batch copy loses a check, a foreign key
    or an index of ``acl_api_keys``, and a model column that differs from the
    migration's (``alembic check``).
    """
    database, config = previous_database
    _insert(
        database,
        "mcp_api_keys",
        [_mcp_key(generate_key("dev"), ALEX), _mcp_key(generate_key("dev"), BOT)],
    )
    schema_before = _key_table_schema(database)
    keys_before = _key_columns(database, "mcp_api_keys")

    command.upgrade(config, REVISION)
    command.downgrade(config, PREVIOUS_REVISION)
    schema_after_downgrade = _key_table_schema(database)
    command.upgrade(config, "head")
    command.check(config)

    assert schema_after_downgrade == schema_before
    assert _key_columns(database, "mcp_api_keys") == keys_before
    assert len(_key_columns(database, "acl_api_keys")) == 2
