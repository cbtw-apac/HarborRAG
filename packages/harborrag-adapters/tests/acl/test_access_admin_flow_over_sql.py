"""HARBORRAG-1551's acceptance criteria, through the admin service over the SQL store.

The engine's own tests run the service on the in-memory store. These run the same service
on SQLite and PostgreSQL, so a rule that only one of the two layers keeps shows here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from harborrag_adapters.repositories.database.control_plane.access_admin_store import (
    SqlAccessAdminStore,
)
from harborrag_adapters.repositories.database.control_plane.engine import (
    create_control_plane_engine,
    create_session_factory,
)
from harborrag_adapters.repositories.database.control_plane.permission_reader import (
    SqlPermissionReader,
)
from harborrag_adapters.repositories.database.control_plane.schemas_access import AclAuditLogRow
from harborrag_core.contracts.errors import HarborNotFoundError, UnknownReferenceError
from harborrag_core.schemas.ids import DocumentId, TenantId, UserId, new_group_id
from harborrag_core.security.access_rules import DenyReason
from harborrag_core.security.canary_corpus import (
    CANARY_CORPUS,
    CANARY_ISSUED_AT,
    PROJECT_A,
    PROJECT_INTERNAL,
    TENANT_A,
    canary_project_id,
    canary_source_id,
)
from harborrag_core.security.grants import (
    Caller,
    CallerAccess,
    CallerKind,
    GrantRole,
    ResourceRef,
)
from harborrag_engine.security import (
    AccessAdminOptions,
    AccessAdminService,
    AccessService,
    AccessServiceOptions,
)

from .conftest import SQL_WORLD_BACKENDS, WorldBackend
from .sql_world import SqlCanaryWorld

pytestmark = [
    pytest.mark.acl,
    pytest.mark.asyncio,
    pytest.mark.parametrize("world_backend", SQL_WORLD_BACKENDS, indirect=True),
]

TENANT = TenantId(TENANT_A)
EMPLOYEES = ResourceRef(TENANT, canary_project_id(PROJECT_A), canary_source_id("employees"))
"""Source 1 of the ticket, in Project 1."""
EMPLOYEES_IN_ANOTHER_PROJECT = ResourceRef(
    TENANT, canary_project_id(PROJECT_INTERNAL), canary_source_id("employees")
)


@dataclass
class _Flow:
    """The admin service over one seeded SQL database.

    Attributes:
        corpus: The seeded canary corpus.
        engine: The owner's engine.
        admin: The service under test; its key cache belongs to no access service.
        now: The wall clock of the admin and access services.
    """

    corpus: SqlCanaryWorld
    engine: AsyncEngine
    admin: AccessAdminService
    reader: SqlPermissionReader
    now: datetime = CANARY_ISSUED_AT

    async def actor(self, name: str) -> CallerAccess:
        """Return the context a fresh process builds for a corpus key."""
        return await self.access(self.corpus.raw_keys[name])

    async def access(self, raw_key: str) -> CallerAccess:
        """Return the context a fresh process builds for ``raw_key``."""
        options = AccessServiceOptions(environment="dev")
        return await AccessService(self.reader, options, clock=lambda: self.now).context_for_key(
            raw_key
        )

    def document(self) -> DocumentId:
        """Return a document of the EMPLOYEES source."""
        return next(
            self.corpus.document(document.source_key, document.name).document_id
            for document in CANARY_CORPUS.documents
            if document.source_key == "employees"
        )

    async def audited(self) -> list[tuple[str, str]]:
        """Return the action and target of every audit row, oldest first."""
        statement = sa.select(AclAuditLogRow.action, AclAuditLogRow.target_id)
        async with self.engine.connect() as connection:
            rows = await connection.execute(statement.order_by(AclAuditLogRow.audit_id))
            return [(row.action, row.target_id) for row in rows]

    async def rows(self, *, access: bool) -> dict[str, list[str]]:
        """Return every row of the access tables, or of all the other ones, by table."""
        async with self.engine.connect() as connection:
            tables = await connection.run_sync(lambda sync: sa.inspect(sync).get_table_names())
            return {
                table: sorted(
                    repr(tuple(row))
                    for row in await connection.execute(
                        sa.select(sa.text("*")).select_from(sa.table(table))
                    )
                )
                for table in tables
                if (table == "tenants" or table.startswith("acl_")) is access
            }


@pytest_asyncio.fixture
async def flow(world_backend: WorldBackend | None) -> AsyncIterator[_Flow]:
    """Yield the admin service on the canary corpus."""
    assert world_backend is not None
    engine = create_control_plane_engine(
        world_backend.owner_url.render_as_string(hide_password=False), poolclass=NullPool
    )
    try:
        corpus = await SqlCanaryWorld.seed(
            engine, CANARY_CORPUS, environment="dev", issued_at=CANARY_ISSUED_AT
        )
        reader = SqlPermissionReader(engine, timeout=timedelta(seconds=5))
        world: _Flow
        admin = AccessAdminService(
            reader,
            SqlAccessAdminStore(create_session_factory(engine)),
            AccessAdminOptions(environment="dev"),
            forget_key=lambda key_id: None,
            clock=lambda: world.now,
        )
        world = _Flow(corpus, engine, admin, reader)
        yield world
    finally:
        await engine.dispose()


async def test_ac1_each_step_returns_its_id_and_writes_one_audit_row(flow: _Flow) -> None:
    """A user, a group, a membership, a grant and a key, then ``explain`` names the grant.

    Kills the mutants: a step that returns no ID, or audits twice or not at all.
    """
    actor = await flow.actor("acl.admin")
    user_id = await flow.admin.add_user(actor, email="sam@example.com", display_name="Sam")
    group_id = await flow.admin.create_group(actor, name="Night shift")
    membership = await flow.admin.add_member(actor, group_id=group_id, user_id=user_id)
    grant_id = await flow.admin.grant(
        actor, group_id=group_id, target=EMPLOYEES, role=GrantRole.READER
    )
    key = await flow.admin.issue_key(
        actor,
        owner=Caller(CallerKind.USER, user_id, TENANT),
        name="sam-laptop",
        lifetime=timedelta(days=1),
    )

    explained = await flow.admin.explain(actor, user_id=user_id, document_id=flow.document())
    by_key = await flow.admin.explain_key(actor, key_id=key.key_id, document_id=flow.document())

    assert await flow.audited() == [
        ("user.added", user_id),
        ("group.created", group_id),
        ("member.added", membership),
        ("grant.added", grant_id),
        ("key.issued", key.key_id),
    ]
    assert (explained.allowed, explained.grant_id) == (True, grant_id)
    assert by_key == explained
    labels = explained.labels
    assert (labels.tenant_id, labels.project_id, labels.source_id) == (
        EMPLOYEES.tenant_id,
        EMPLOYEES.project_id,
        EMPLOYEES.source_id,
    )
    assert [grant.grant_id for grant in (await flow.access(key.raw_key)).grants] == [grant_id]


async def test_ac2_a_revoked_grant_stops_counting_and_touches_only_access_tables(
    flow: _Flow,
) -> None:
    """Sixty seconds after the revocation the user is refused, with one audit row for it.

    Every other table of the control database, the documents and their versions included,
    is the same row for row. The service holds no vector or graph port, so it cannot reach
    those stores. Kills the mutant: a change that relabels or touches a document.
    """
    actor = await flow.actor("acl.admin")
    reader_id = flow.corpus.user_id("hr.user")
    before = await flow.admin.explain(actor, user_id=reader_id, document_id=flow.document())
    assert before.grant_id is not None
    untouched = await flow.rows(access=False)
    assert untouched["documents"] and untouched["document_versions"]

    await flow.admin.revoke_grant(actor, grant_id=before.grant_id)
    flow.now += timedelta(seconds=60)

    after = await flow.admin.explain(actor, user_id=reader_id, document_id=flow.document())
    assert (after.allowed, after.grant_id) == (False, None)
    assert after.reason is DenyReason.NO_COVERING_GRANT
    assert await flow.audited() == [("grant.revoked", before.grant_id)]
    assert await flow.rows(access=False) == untouched


async def test_ac3_an_unknown_group_and_a_source_under_another_project_are_refused(
    flow: _Flow,
) -> None:
    """Each refusal names the reference at fault and writes nothing, no audit row included.

    Kills the mutants: the source checked without its project, and a missing group stored.
    """
    actor = await flow.actor("acl.admin")
    readers = flow.corpus.group_id("HR")
    before = await flow.rows(access=True)

    for group_id, target, field in (
        (new_group_id(), EMPLOYEES, "group_id"),
        (readers, EMPLOYEES_IN_ANOTHER_PROJECT, "source_id"),
    ):
        with pytest.raises(UnknownReferenceError) as refusal:
            await flow.admin.grant(actor, group_id=group_id, target=target, role=GrantRole.READER)
        assert refusal.value.details == {"field": field}

    assert await flow.rows(access=True) == before


async def test_ac4_a_project_admin_cannot_grant_on_another_project(flow: _Flow) -> None:
    """Kills the mutant: the actor's own grants left out of the decision."""
    tenant_admin = await flow.actor("acl.admin")
    member: UserId = flow.corpus.user_id("nogroup.user")
    admins = await flow.admin.create_group(tenant_admin, name="Project 1 admins")
    await flow.admin.add_member(tenant_admin, group_id=admins, user_id=member)
    project = ResourceRef(TENANT, canary_project_id(PROJECT_A))
    await flow.admin.grant(tenant_admin, group_id=admins, target=project, role=GrantRole.ADMIN)
    actor = await flow.actor("nogroup.user")
    readers = flow.corpus.group_id("HR")
    before = await flow.rows(access=True)

    with pytest.raises(HarborNotFoundError):
        await flow.admin.grant(
            actor,
            group_id=readers,
            target=ResourceRef(TENANT, canary_project_id(PROJECT_INTERNAL)),
            role=GrantRole.READER,
        )

    assert await flow.rows(access=True) == before
    assert await flow.admin.grant(actor, group_id=readers, target=project, role=GrantRole.READER)


async def test_ac5_explain_names_no_grant_for_a_user_without_one(flow: _Flow) -> None:
    """Kills the mutant: the actor's grants, which cover the document, decide for the user."""
    actor = await flow.actor("acl.admin")

    explained = await flow.admin.explain(
        actor, user_id=flow.corpus.user_id("eng.user"), document_id=flow.document()
    )

    assert (explained.allowed, explained.grant_id) == (False, None)
    assert explained.reason is DenyReason.NO_COVERING_GRANT
    assert explained.labels.source_id == EMPLOYEES.source_id
