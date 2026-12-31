"""The database refuses an ``acl_api_keys`` row that breaks a rule of the key table.

The table now holds every key, so these checks are the last line behind the admin service:
a wildcard tenant, for one, would read as a grant on every tenant downstream.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
)
from harborrag_adapters.repositories.database.control_plane.schemas import TenantRow
from harborrag_adapters.repositories.database.control_plane.schemas_access import (
    AclApiKeyRow,
    AclGroupRow,
)
from harborrag_core.security.canary_corpus import CANARY_ISSUED_AT

from .conftest import SQL_WORLD_BACKENDS, WorldBackend

pytestmark = [
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.parametrize("world_backend", SQL_WORLD_BACKENDS, indirect=True),
]

TENANT = "engineering"
KEY_ID = "0123456789abcdef01234567"
SECRET_HASH = "0123456789abcdef" * 4


@pytest.mark.parametrize(
    ("column", "value", "check"),
    [
        ("environment", "qa", "ck_acl_api_keys_env"),
        ("expires_at", CANARY_ISSUED_AT, "ck_acl_api_keys_expiry"),
        ("expires_at", CANARY_ISSUED_AT - timedelta(days=1), "ck_acl_api_keys_expiry"),
        ("tenant_id", "*", "ck_acl_api_keys_tenant"),
        ("key_id", KEY_ID[:-1], "ck_acl_api_keys_key_id"),
        ("key_id", KEY_ID.upper(), "ck_acl_api_keys_key_id"),
        ("key_id", "z" * 24, "ck_acl_api_keys_key_id"),
        ("secret_hash", SECRET_HASH[:-1], "ck_acl_api_keys_hash"),
        ("secret_hash", SECRET_HASH.upper(), "ck_acl_api_keys_hash"),
        ("secret_hash", "z" * 64, "ck_acl_api_keys_hash"),
    ],
    ids=[
        "unknown-environment",
        "expires-at-creation",
        "expires-before-creation",
        "wildcard-tenant",
        "short-id",
        "uppercase-id",
        "non-hex-id",
        "short-hash",
        "uppercase-hash",
        "non-hex-hash",
    ],
)
async def test_a_row_that_breaks_a_key_rule_is_refused_by_its_own_check(
    world_backend: WorldBackend | None, column: str, value: object, check: str
) -> None:
    """Kills the mutant: the named check dropped, or replaced by one that always holds."""
    assert world_backend is not None
    engine = create_control_plane_engine(
        world_backend.owner_url.render_as_string(hide_password=False), poolclass=NullPool
    )
    row = {
        "key_id": KEY_ID,
        "tenant_id": TENANT,
        "group_id": "grp_team",
        "name": "ci",
        "secret_hash": SECRET_HASH,
        "environment": "staging",
        "created_at": CANARY_ISSUED_AT,
        "created_by": "op",
        "expires_at": CANARY_ISSUED_AT + timedelta(days=1),
    }
    try:
        async with engine.begin() as connection:
            await connection.execute(
                sa.insert(TenantRow).values(tenant_id=TENANT, created_at=CANARY_ISSUED_AT)
            )
            await connection.execute(
                sa.insert(AclGroupRow).values(
                    group_id="grp_team",
                    tenant_id=TENANT,
                    name="team",
                    created_at=CANARY_ISSUED_AT,
                    created_by="op",
                )
            )

        with pytest.raises(IntegrityError) as refusal:
            async with engine.begin() as connection:
                await connection.execute(sa.insert(AclApiKeyRow).values(**{**row, column: value}))
        async with engine.begin() as connection:
            await connection.execute(sa.insert(AclApiKeyRow).values(**row))
    finally:
        await engine.dispose()

    assert check in str(refusal.value.orig)
