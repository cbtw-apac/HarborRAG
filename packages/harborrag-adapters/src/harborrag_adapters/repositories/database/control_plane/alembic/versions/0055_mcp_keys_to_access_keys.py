"""Move every MCP key into acl_api_keys, under a service group of the key's owner.

Each ``mcp_api_keys`` row is copied into ``acl_api_keys`` with its key ID, secret hash,
dates and revocation unchanged, so a raw key that verified before still verifies. The
keys of one tenant and owner join the group ``mcp-<owner>``, which holds a reader grant on
the whole tenant, and ``legacy_owner`` keeps the old owner. A group name longer than 128
characters is cut and ends in a digest of the owner, so two long owners never share one.
A check refuses a ``legacy_owner`` that holds a colon, so an old owner can never read as
a ``user:<id>`` or ``group:<id>`` principal; a key whose owner holds one stops the
upgrade. Group and grant IDs derive from the tenant and the owner, and each insert skips a
row whose ID exists, so a second run inserts nothing. Each group, grant and key a run
inserts gets one audit row by ``system:migration:0055`` that holds IDs only. A group
name another group of the tenant already holds stops the upgrade, naming both.

``mcp_api_keys`` stays, for the downgrade, but triggers that exist only here, not in the
models, refuse every write to it. Nothing reads it any more, so a revocation that an older
release wrote there would report success while the key kept working.

On PostgreSQL the MCP reader role reads ``acl_api_keys`` in place of ``mcp_api_keys``.
The two table lists are frozen here on purpose: ``control_plane.reader_grants`` keeps the
server's copy, and a test keeps 0051's list, less the removed tables and plus the added
ones, equal to it. The search login and its reader role also lose every privilege they
hold on a sequence in ``public``, and every default privilege that would give them a
later table or sequence; one the migrating role cannot remove stops the upgrade with the
clause to run. The module imports no model and no core code.

Revision ID: 0055
Revises: 0054

Phase: data
Reversible: yes, with revocations carried back. The downgrade first locks acl_api_keys
            and drops the triggers on mcp_api_keys. For each migrated key whose
            mcp_api_keys row is unrevoked, the downgrade copies the key's revocation
            back, and it keeps the earlier expiry of the two. It then deletes the
            migrated keys and the grants and groups this revision created, swaps the MCP
            reader role's grant back, and drops the legacy_owner check and column. A
            membership, grant or key this revision did not create that names one of its
            groups stops the downgrade before any change. The audit rows and tenants
            rows stay, and the sequence and default privileges the access roles lost
            are not given back
Touches: tenants (new rows only), acl_groups, acl_grants, acl_api_keys (new column
         legacy_owner and its check ck_acl_api_keys_legacy_owner_no_colon) and
         acl_audit_log, one row per MCP key and per tenant and owner;
         mcp_api_keys (triggers; its rows on downgrade only); SELECT on acl_api_keys and
         mcp_api_keys for harborrag_mcp_read; the sequence and default privileges of
         harborrag_search and harborrag_access_read
Locks: row locks, plus a catalog update for the grants. On PostgreSQL lock_timeout
       5s comes first. Adding legacy_owner, the first change, takes an ACCESS EXCLUSIVE
       lock on acl_api_keys without rewriting it, and the lock is held until 0055
       commits, so every read of acl_api_keys waits for the whole key copy and the grant
       changes. A SHARE ROW EXCLUSIVE lock on mcp_api_keys comes next, so a revocation
       still open when 0055 starts is waited for and copied. The legacy_owner check is
       added NOT VALID after the copy and then validated, under the first lock. The
       downgrade takes the ACCESS EXCLUSIVE lock
       first, so a revocation still open then is carried back too.
       SQLite adds the column in place, and copies acl_api_keys in batch mode to add the
       check and to drop both.
       Offline (--sql) mode works on PostgreSQL only. It emits the column, its check,
       the triggers and the grants but moves no key, so a database stamped that way has
       no migrated key. On SQLite, Alembic refuses it, here as in 0052, because batch
       mode must read the table from a live database
Deploy: before the release that repoints the key adapters to acl_api_keys; both ship in
        the same release. Stop every process of the old release first: one that connects
        as the owner still reads mcp_api_keys, where no later revocation arrives
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any, NamedTuple

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None

_ACTOR = "system:migration:0055"
_GROUP_CREATED = "group.created"
_GRANT_ADDED = "grant.added"
_KEY_ISSUED = "key.issued"
_READER = "reader"
_GROUP_NAME_LENGTH = 128
_GROUP_NAME_DIGEST_LENGTH = 8
_ID_HEX_LENGTH = 32

_MCP_READER_ROLE = "harborrag_mcp_read"
_MCP_READER_TABLES_ADDED = ("acl_api_keys",)
_MCP_READER_TABLES_REMOVED = ("mcp_api_keys",)

_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"
_ADD_LEGACY_OWNER = "ALTER TABLE acl_api_keys ADD COLUMN IF NOT EXISTS legacy_owner VARCHAR(128)"
_DROP_LEGACY_OWNER = "ALTER TABLE acl_api_keys DROP COLUMN legacy_owner"
_OWNER_CHECK = "ck_acl_api_keys_legacy_owner_no_colon"
_OWNER_RULE = "legacy_owner IS NULL OR replace(legacy_owner, ':', '') = legacy_owner"
"""Not ``LIKE``, which stops at a NUL on SQLite and would miss a colon behind it."""
_ADD_OWNER_CHECK_NOT_VALID = f"""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_catalog.pg_constraint
        WHERE conname = '{_OWNER_CHECK}' AND conrelid = 'acl_api_keys'::regclass
    ) THEN
        ALTER TABLE acl_api_keys ADD CONSTRAINT {_OWNER_CHECK}
            CHECK ({_OWNER_RULE}) NOT VALID;
    END IF;
END
$$
"""
_VALIDATE_OWNER_CHECK = f"ALTER TABLE acl_api_keys VALIDATE CONSTRAINT {_OWNER_CHECK}"
_DROP_OWNER_CHECK = f"ALTER TABLE acl_api_keys DROP CONSTRAINT IF EXISTS {_OWNER_CHECK}"

_LOCK_OLD_KEYS = "LOCK TABLE mcp_api_keys IN SHARE ROW EXCLUSIVE MODE"
_LOCK_KEYS = "LOCK TABLE acl_api_keys IN ACCESS EXCLUSIVE MODE"
_KEYS_MOVED_MESSAGE = (
    "mcp_api_keys moved to acl_api_keys in HarborRAG 2.1.0: run the command with that release"
)
_PG_REFUSE_FUNCTION = f"""
CREATE OR REPLACE FUNCTION mcp_api_keys_moved() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '{_KEYS_MOVED_MESSAGE}';
END
$$
"""
_PG_REFUSE_WRITES = (
    _PG_REFUSE_FUNCTION,
    "DROP TRIGGER IF EXISTS trg_mcp_api_keys_moved ON mcp_api_keys",
    "CREATE TRIGGER trg_mcp_api_keys_moved "
    "BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON mcp_api_keys "
    "FOR EACH STATEMENT EXECUTE FUNCTION mcp_api_keys_moved()",
)
_PG_ALLOW_WRITES = (
    "DROP TRIGGER IF EXISTS trg_mcp_api_keys_moved ON mcp_api_keys",
    "DROP FUNCTION IF EXISTS mcp_api_keys_moved()",
)
_SQLITE_WRITES = ("insert", "update", "delete")
_SQLITE_REFUSE_WRITES = tuple(
    f"CREATE TRIGGER IF NOT EXISTS trg_mcp_api_keys_moved_{write} "
    f"BEFORE {write.upper()} ON mcp_api_keys "
    f"BEGIN SELECT RAISE(ABORT, '{_KEYS_MOVED_MESSAGE}'); END"
    for write in _SQLITE_WRITES
)
_SQLITE_ALLOW_WRITES = tuple(
    f"DROP TRIGGER IF EXISTS trg_mcp_api_keys_moved_{write}" for write in _SQLITE_WRITES
)
_KEY_TABLE_ONLY = {"resolve_fks": False}
"""Reflect acl_api_keys alone for a SQLite batch copy, not the tables its keys refer to."""

_TIMESTAMP = sa.DateTime(timezone=True)
_GROUPS = sa.table(
    "acl_groups",
    sa.column("group_id", sa.String),
    sa.column("tenant_id", sa.String),
    sa.column("name", sa.String),
    sa.column("created_at", _TIMESTAMP),
    sa.column("created_by", sa.Text),
)
_GRANTS = sa.table(
    "acl_grants",
    sa.column("grant_id", sa.String),
    sa.column("group_id", sa.String),
    sa.column("tenant_id", sa.String),
    sa.column("role", sa.String),
    sa.column("created_at", _TIMESTAMP),
    sa.column("created_by", sa.Text),
)
_AUDIT_LOG = sa.table(
    "acl_audit_log",
    sa.column("occurred_at", _TIMESTAMP),
    sa.column("tenant_id", sa.String),
    sa.column("actor", sa.String),
    sa.column("actor_key_id", sa.String),
    sa.column("action", sa.String),
    sa.column("target_kind", sa.String),
    sa.column("target_id", sa.String),
    sa.column("details", sa.JSON().with_variant(JSONB(), "postgresql")),
)

_FILL_TENANTS = sa.text(
    """
    INSERT INTO tenants (tenant_id, created_at)
    SELECT DISTINCT keys.tenant_id, CURRENT_TIMESTAMP
    FROM mcp_api_keys AS keys
    WHERE NOT EXISTS (SELECT 1 FROM tenants WHERE tenants.tenant_id = keys.tenant_id)
    """
)

_KEY_OWNERS = sa.text(
    "SELECT DISTINCT tenant_id, owner FROM mcp_api_keys ORDER BY tenant_id, owner"
)

_NAME_HOLDER = sa.text(
    """
    SELECT group_id FROM acl_groups
    WHERE tenant_id = :tenant_id AND name = :name AND group_id <> :group_id
    """
)

_ABSENT_KEYS = sa.text(
    """
    SELECT keys.key_id, keys.tenant_id, keys.owner
    FROM mcp_api_keys AS keys
    WHERE NOT EXISTS (SELECT 1 FROM acl_api_keys WHERE acl_api_keys.key_id = keys.key_id)
    ORDER BY keys.key_id
    """
)

_COPY_KEY = sa.text(
    """
    INSERT INTO acl_api_keys (
        key_id, tenant_id, user_id, group_id, name, secret_hash, environment, created_at,
        created_by, expires_at, revoked_at, revoked_by, revocation_reason, legacy_owner
    )
    SELECT key_id, tenant_id, NULL, :group_id, name, secret_hash, environment, created_at,
        created_by, expires_at, revoked_at, revoked_by, revocation_reason, owner
    FROM mcp_api_keys
    WHERE key_id = :key_id
    """
)

_FOREIGN_ROWS_ON_MIGRATED_GROUPS = sa.text(
    """
    WITH migrated_groups AS (SELECT group_id FROM acl_groups WHERE created_by = :actor)
    SELECT
        (
            SELECT count(*) FROM acl_group_memberships
            WHERE group_id IN (SELECT group_id FROM migrated_groups)
        )
        + (
            SELECT count(*) FROM acl_grants
            WHERE created_by <> :actor AND group_id IN (SELECT group_id FROM migrated_groups)
        )
        + (
            SELECT count(*) FROM acl_api_keys AS keys
            WHERE keys.group_id IN (SELECT group_id FROM migrated_groups)
              AND NOT EXISTS (SELECT 1 FROM mcp_api_keys WHERE mcp_api_keys.key_id = keys.key_id)
        )
    """
)

_CARRY_REVOCATIONS_BACK = sa.text(
    """
    UPDATE mcp_api_keys
    SET revoked_at = (
            SELECT keys.revoked_at FROM acl_api_keys AS keys
            WHERE keys.key_id = mcp_api_keys.key_id
        ),
        revoked_by = (
            SELECT keys.revoked_by FROM acl_api_keys AS keys
            WHERE keys.key_id = mcp_api_keys.key_id
        ),
        revocation_reason = (
            SELECT keys.revocation_reason FROM acl_api_keys AS keys
            WHERE keys.key_id = mcp_api_keys.key_id
        )
    WHERE revoked_at IS NULL
      AND EXISTS (
          SELECT 1 FROM acl_api_keys AS keys
          WHERE keys.key_id = mcp_api_keys.key_id AND keys.revoked_at IS NOT NULL
      )
    """
)

_CARRY_EARLIER_EXPIRY_BACK = sa.text(
    """
    UPDATE mcp_api_keys
    SET expires_at = (
        SELECT keys.expires_at FROM acl_api_keys AS keys
        WHERE keys.key_id = mcp_api_keys.key_id
    )
    WHERE EXISTS (
        SELECT 1 FROM acl_api_keys AS keys
        WHERE keys.key_id = mcp_api_keys.key_id AND keys.expires_at < mcp_api_keys.expires_at
    )
    """
)

_DELETE_MIGRATED_KEYS = sa.text(
    """
    DELETE FROM acl_api_keys
    WHERE EXISTS (SELECT 1 FROM mcp_api_keys WHERE mcp_api_keys.key_id = acl_api_keys.key_id)
    """
)
_DELETE_MIGRATED_GRANTS = sa.text("DELETE FROM acl_grants WHERE created_by = :actor")
_DELETE_MIGRATED_GROUPS = sa.text("DELETE FROM acl_groups WHERE created_by = :actor")


def _swap_mcp_reader_grant(granted: tuple[str, ...], revoked: tuple[str, ...]) -> str:
    """Return a block that grants ``granted`` to the MCP reader role and revokes ``revoked``.

    The block does nothing when the role does not exist.
    """
    statements = [
        *(f"GRANT SELECT ON TABLE public.{table} TO {_MCP_READER_ROLE};" for table in granted),
        *(f"REVOKE ALL ON TABLE public.{table} FROM {_MCP_READER_ROLE};" for table in revoked),
    ]
    body = "\n        ".join(statements)
    return f"""
DO $$
BEGIN
    IF to_regrole('{_MCP_READER_ROLE}') IS NOT NULL THEN
        {body}
    END IF;
END
$$
"""


_MOVE_MCP_READER_GRANT = _swap_mcp_reader_grant(
    _MCP_READER_TABLES_ADDED, _MCP_READER_TABLES_REMOVED
)
_RESTORE_MCP_READER_GRANT = _swap_mcp_reader_grant(
    _MCP_READER_TABLES_REMOVED, _MCP_READER_TABLES_ADDED
)

_REVOKE_ACCESS_SEQUENCES = """
DO $$
DECLARE
    access_sequence_acl CURSOR FOR
        SELECT DISTINCT
            c.relname AS sequence_name,
            grantee.rolname AS role_name,
            item.grantor::regrole::text AS grantor_name
        FROM pg_catalog.pg_class AS c
        JOIN pg_catalog.pg_namespace AS space ON space.oid = c.relnamespace
        CROSS JOIN LATERAL aclexplode(c.relacl) AS item
        JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = item.grantee
        WHERE space.nspname = 'public'
          AND c.relkind = 'S'
          AND grantee.rolname IN ('harborrag_search', 'harborrag_access_read');
    remaining text;
BEGIN
    FOR held IN access_sequence_acl
    LOOP
        BEGIN
            EXECUTE format(
                'REVOKE ALL ON SEQUENCE public.%I FROM %I', held.sequence_name, held.role_name
            );
        EXCEPTION WHEN insufficient_privilege THEN
            NULL;
        END;
    END LOOP;
    FOR held IN access_sequence_acl
    LOOP
        remaining := concat_ws(
            '; ',
            remaining,
            format('%s to %s by %s', held.sequence_name, held.role_name, held.grantor_name)
        );
    END LOOP;
    IF remaining IS NOT NULL THEN
        RAISE EXCEPTION 'the access roles still hold a privilege on sequences: %', remaining
            USING HINT = 'As a superuser, run SET ROLE <by role> and then '
                'REVOKE ALL ON SEQUENCE <sequence> FROM <to role> for each; '
                'then apply the migrations again.';
    END IF;
END
$$
"""

_REMOVE_ACCESS_DEFAULT_PRIVILEGES = """
DO $$
DECLARE
    access_default_acl CURSOR FOR
        SELECT DISTINCT
            format(
                'FOR ROLE %s%s',
                acl.defaclrole::regrole::text,
                CASE
                    WHEN space.nspname IS NULL THEN ''
                    ELSE format(' IN SCHEMA %I', space.nspname)
                END
            ) AS clause,
            CASE acl.defaclobjtype WHEN 'S' THEN 'SEQUENCES' ELSE 'TABLES' END AS objects,
            grantee.rolname AS role_name
        FROM pg_catalog.pg_default_acl AS acl
        LEFT JOIN pg_catalog.pg_namespace AS space ON space.oid = acl.defaclnamespace
        CROSS JOIN LATERAL aclexplode(acl.defaclacl) AS item
        JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = item.grantee
        WHERE acl.defaclobjtype IN ('r', 'S')
          AND grantee.rolname IN ('harborrag_search', 'harborrag_access_read');
    remaining text;
BEGIN
    FOR entry IN access_default_acl
    LOOP
        BEGIN
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES %s REVOKE ALL ON %s FROM %I',
                entry.clause, entry.objects, entry.role_name
            );
        EXCEPTION WHEN insufficient_privilege THEN
            NULL;
        END;
    END LOOP;
    FOR entry IN access_default_acl
    LOOP
        remaining := concat_ws(
            '; ',
            remaining,
            format('%s ON %s FROM %I', entry.clause, entry.objects, entry.role_name)
        );
    END LOOP;
    IF remaining IS NOT NULL THEN
        RAISE EXCEPTION 'default privileges still give the access roles later objects: %',
            remaining
            USING HINT = 'As a superuser or as that role, run ALTER DEFAULT PRIVILEGES '
                '<FOR ROLE ...> REVOKE ALL ON <TABLES or SEQUENCES> FROM <role> for each; '
                'then apply the migrations again.';
    END IF;
END
$$
"""


class _ServiceGroup(NamedTuple):
    """The group, and its tenant reader grant, that the keys of one owner join.

    Attributes:
        tenant_id: Tenant of the keys.
        owner: The keys' owner in ``mcp_api_keys``.
        group_id: ``grp_`` and 32 hex characters of the SHA-256 of tenant and owner.
        grant_id: ``gnt_`` and 32 hex characters of the SHA-256 of tenant, owner and role.
        name: ``mcp-<owner>``, or its start and a digest when that is over 128 characters.
    """

    tenant_id: str
    owner: str
    group_id: str
    grant_id: str
    name: str


def _digest(value: str) -> str:
    """Return the first 32 hex characters of the SHA-256 of ``value``."""
    return hashlib.sha256(value.encode()).hexdigest()[:_ID_HEX_LENGTH]


def _service_groups(
    key_owners: Collection[tuple[str, str]],
) -> dict[tuple[str, str], _ServiceGroup]:
    """Return the group of each tenant and owner, no two of a tenant with the same name.

    Args:
        key_owners: The tenant and owner of every MCP key, each pair once.
    """
    names = {(tenant_id, f"mcp-{owner}") for tenant_id, owner in key_owners}
    return {
        (tenant_id, owner): _service_group(tenant_id, owner, names)
        for tenant_id, owner in key_owners
    }


def _service_group(tenant_id: str, owner: str, names: Collection[tuple[str, str]]) -> _ServiceGroup:
    """Return the group and grant of one tenant and owner; ``names`` are every full name."""
    return _ServiceGroup(
        tenant_id=tenant_id,
        owner=owner,
        group_id=f"grp_{_digest(f'{tenant_id}:{owner}')}",
        grant_id=f"gnt_{_digest(f'{tenant_id}:{owner}:{_READER}')}",
        name=_group_name(tenant_id, owner, names),
    )


def _group_name(tenant_id: str, owner: str, names: Collection[tuple[str, str]]) -> str:
    """Return ``mcp-<owner>``, or its start and a digest of the owner when that is too long.

    The digest grows past its first 8 characters while the cut name is the full name of
    another owner of the tenant.
    """
    name = f"mcp-{owner}"
    if len(name) <= _GROUP_NAME_LENGTH:
        return name
    for length in range(_GROUP_NAME_DIGEST_LENGTH, _ID_HEX_LENGTH + 1):
        cut = f"{name[: _GROUP_NAME_LENGTH - length - 1]}-{_digest(owner)[:length]}"
        if (tenant_id, cut) not in names:
            break
    return cut


def _on_postgres() -> bool:
    """Whether the migration runs against Postgres, online or as emitted SQL."""
    return op.get_context().dialect.name == "postgresql"


def _audit_entry(
    tenant_id: str, action: str, target: tuple[str, str], details: dict[str, object]
) -> dict[str, object]:
    """Return the columns of one audit row this revision writes, its time left out.

    Args:
        tenant_id: Tenant of the group, grant or key.
        action: What was created, as the admin store names it.
        target: The kind of the created row and its ID.
        details: IDs of the related rows, never an owner, a key name or a hash.

    Returns:
        Column name to value.
    """
    target_kind, target_id = target
    return {
        "tenant_id": tenant_id,
        "actor": _ACTOR,
        "actor_key_id": None,
        "action": action,
        "target_kind": target_kind,
        "target_id": target_id,
        "details": details,
    }


def _existing_ids(
    connection: sa.Connection, column: sa.ColumnClause[Any], ids: list[str]
) -> set[str]:
    """Return those of ``ids`` that ``column`` already holds."""
    if not ids:
        return set()
    return set(connection.scalars(sa.select(column).where(column.in_(ids))))


def _refuse_name_clashes(connection: sa.Connection, groups: Collection[_ServiceGroup]) -> None:
    """Stop the upgrade when another group of a tenant already holds a group's name.

    Args:
        connection: The revision's connection.
        groups: The groups the migration is about to create.

    Raises:
        RuntimeError: A group the migration did not create holds the name; the message
            names the tenant, the name and that group.
    """
    for group in groups:
        holder = connection.scalar(
            _NAME_HOLDER,
            {"tenant_id": group.tenant_id, "name": group.name, "group_id": group.group_id},
        )
        if holder is not None:
            raise RuntimeError(
                f"0055 cannot create group {group.name!r} in tenant {group.tenant_id}: "
                f"group {holder} already holds that name; rename that group, then apply "
                "the migrations again"
            )


def _insert_absent_groups(
    connection: sa.Connection, groups: Collection[_ServiceGroup], now: datetime
) -> list[dict[str, object]]:
    """Insert the groups whose ID is absent and return their audit rows."""
    existing = _existing_ids(connection, _GROUPS.c.group_id, [group.group_id for group in groups])
    created = [group for group in groups if group.group_id not in existing]
    if created:
        connection.execute(
            sa.insert(_GROUPS),
            [
                {
                    "group_id": group.group_id,
                    "tenant_id": group.tenant_id,
                    "name": group.name,
                    "created_at": now,
                    "created_by": _ACTOR,
                }
                for group in created
            ],
        )
    return [
        _audit_entry(group.tenant_id, _GROUP_CREATED, ("group", group.group_id), {})
        for group in created
    ]


def _insert_absent_grants(
    connection: sa.Connection, groups: Collection[_ServiceGroup], now: datetime
) -> list[dict[str, object]]:
    """Insert the tenant reader grants whose ID is absent and return their audit rows."""
    existing = _existing_ids(connection, _GRANTS.c.grant_id, [group.grant_id for group in groups])
    created = [group for group in groups if group.grant_id not in existing]
    if created:
        connection.execute(
            sa.insert(_GRANTS),
            [
                {
                    "grant_id": group.grant_id,
                    "group_id": group.group_id,
                    "tenant_id": group.tenant_id,
                    "role": _READER,
                    "created_at": now,
                    "created_by": _ACTOR,
                }
                for group in created
            ],
        )
    return [
        _audit_entry(
            group.tenant_id,
            _GRANT_ADDED,
            ("grant", group.grant_id),
            {"group_id": group.group_id, "project_id": None, "source_id": None, "role": _READER},
        )
        for group in created
    ]


def _copy_absent_keys(
    connection: sa.Connection, groups: Mapping[tuple[str, str], _ServiceGroup]
) -> list[dict[str, object]]:
    """Copy the MCP keys absent from acl_api_keys into their groups; return the audit rows."""
    absent = [
        (key_id, groups[(tenant_id, owner)])
        for key_id, tenant_id, owner in connection.execute(_ABSENT_KEYS)
    ]
    if absent:
        connection.execute(
            _COPY_KEY,
            [{"key_id": key_id, "group_id": group.group_id} for key_id, group in absent],
        )
    return [
        _audit_entry(
            group.tenant_id, _KEY_ISSUED, ("key", key_id), {"owner": f"group:{group.group_id}"}
        )
        for key_id, group in absent
    ]


def _move_keys(connection: sa.Connection) -> None:
    """Fill the keys' tenants, then copy each absent key, group and grant, with audit rows."""
    now = datetime.now(UTC)
    connection.execute(_FILL_TENANTS)
    groups = _service_groups(
        [(tenant_id, owner) for tenant_id, owner in connection.execute(_KEY_OWNERS)]
    )
    _refuse_name_clashes(connection, groups.values())
    audit = [
        *_insert_absent_groups(connection, groups.values(), now),
        *_insert_absent_grants(connection, groups.values(), now),
        *_copy_absent_keys(connection, groups),
    ]
    if audit:
        connection.execute(
            sa.insert(_AUDIT_LOG), [{**entry, "occurred_at": now} for entry in audit]
        )


def _refuse_foreign_rows(connection: sa.Connection) -> None:
    """Stop the downgrade while a row of another maker names a group the upgrade created.

    Args:
        connection: The revision's connection.

    Raises:
        RuntimeError: A membership, grant or key the migration did not create names one
            of its groups; nothing has changed.
    """
    foreign_rows = connection.scalar(_FOREIGN_ROWS_ON_MIGRATED_GROUPS, {"actor": _ACTOR})
    if foreign_rows:
        raise RuntimeError(
            f"0055 cannot be downgraded: {foreign_rows} memberships, grants or keys it did "
            "not create name the groups it created; remove them, then downgrade again"
        )


def _move_keys_back(connection: sa.Connection) -> None:
    """Carry revocations and earlier expiries back, then delete what the upgrade created."""
    actor = {"actor": _ACTOR}
    connection.execute(_CARRY_REVOCATIONS_BACK)
    connection.execute(_CARRY_EARLIER_EXPIRY_BACK)
    connection.execute(_DELETE_MIGRATED_KEYS)
    connection.execute(_DELETE_MIGRATED_GRANTS, actor)
    connection.execute(_DELETE_MIGRATED_GROUPS, actor)


def _legacy_owner_column() -> sa.Column[str]:
    """Return the nullable column that keeps a migrated key's old owner."""
    return sa.Column("legacy_owner", sa.String(128), nullable=True)


def _has_legacy_owner() -> bool:
    """Whether an earlier run of this revision already added ``legacy_owner``."""
    columns = sa.inspect(op.get_bind()).get_columns("acl_api_keys")
    return any(column["name"] == "legacy_owner" for column in columns)


def _add_legacy_owner() -> None:
    """Add ``legacy_owner`` to acl_api_keys, unless an earlier run of this revision did."""
    if _on_postgres():
        op.execute(_ADD_LEGACY_OWNER)
        return
    if not op.get_context().as_sql and _has_legacy_owner():
        return
    with op.batch_alter_table("acl_api_keys") as batch:
        batch.add_column(_legacy_owner_column())


def _has_owner_check() -> bool:
    """Whether acl_api_keys already holds the ``legacy_owner`` check."""
    checks = sa.inspect(op.get_bind()).get_check_constraints("acl_api_keys")
    return any(check["name"] == _OWNER_CHECK for check in checks)


def _add_owner_check() -> None:
    """Refuse a ``legacy_owner`` with a colon, unless an earlier run already added the check.

    PostgreSQL adds the check NOT VALID, then validates the rows already copied. SQLite
    copies the table in batch mode with the check, which refuses such a row the same way.
    """
    if _on_postgres():
        op.execute(_ADD_OWNER_CHECK_NOT_VALID)
        op.execute(_VALIDATE_OWNER_CHECK)
        return
    if not op.get_context().as_sql and _has_owner_check():
        return
    with op.batch_alter_table("acl_api_keys", reflect_kwargs=_KEY_TABLE_ONLY) as batch:
        batch.create_check_constraint(_OWNER_CHECK, _OWNER_RULE)


def _drop_legacy_owner() -> None:
    """Drop the ``legacy_owner`` check, where it exists, and the column from acl_api_keys."""
    if _on_postgres():
        op.execute(_DROP_OWNER_CHECK)
        op.execute(_DROP_LEGACY_OWNER)
        return
    owner_check = op.get_context().as_sql or _has_owner_check()
    with op.batch_alter_table("acl_api_keys", reflect_kwargs=_KEY_TABLE_ONLY) as batch:
        if owner_check:
            batch.drop_constraint(_OWNER_CHECK, type_="check")
        batch.drop_column("legacy_owner")


def _set_old_table_writes(*, allowed: bool) -> None:
    """Drop the triggers that refuse writes to mcp_api_keys, or create them."""
    allow, refuse = (
        (_PG_ALLOW_WRITES, _PG_REFUSE_WRITES)
        if _on_postgres()
        else (_SQLITE_ALLOW_WRITES, _SQLITE_REFUSE_WRITES)
    )
    for statement in allow if allowed else refuse:
        op.execute(statement)


def upgrade() -> None:
    """Copy every MCP key under its owner's group, check the old owners, move the grant."""
    postgres = _on_postgres()
    if postgres:
        op.execute(_LOCK_TIMEOUT)
    _add_legacy_owner()
    if postgres:
        op.execute(_LOCK_OLD_KEYS)
    if op.get_context().as_sql:
        op.execute("-- 0055 moves MCP keys only when run against a database")
    else:
        _move_keys(op.get_bind())
    _add_owner_check()
    _set_old_table_writes(allowed=False)
    if postgres:
        op.execute(_MOVE_MCP_READER_GRANT)
        op.execute(_REVOKE_ACCESS_SEQUENCES)
        op.execute(_REMOVE_ACCESS_DEFAULT_PRIVILEGES)


def downgrade() -> None:
    """Carry revocations back, delete what the upgrade created and give back the old grant."""
    postgres = _on_postgres()
    if postgres:
        op.execute(_LOCK_TIMEOUT)
        op.execute(_LOCK_KEYS)
    if op.get_context().as_sql:
        op.execute("-- 0055 moves MCP keys back only when run against a database")
        _set_old_table_writes(allowed=True)
    else:
        _refuse_foreign_rows(op.get_bind())
        _set_old_table_writes(allowed=True)
        _move_keys_back(op.get_bind())
    if postgres:
        op.execute(_RESTORE_MCP_READER_GRANT)
    _drop_legacy_owner()
