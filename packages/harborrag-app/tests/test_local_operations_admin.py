"""LocalOperations runs the admin operations over the connection and project services."""

from __future__ import annotations

from dataclasses import replace

import pytest
from app_test_fixtures import MockAppService

from harborrag_app.operations import (
    ConnectionRef,
    LocalOperations,
    Saved,
    Scope,
    Tagged,
)
from harborrag_app.operations.principal import Principal
from harborrag_app.operations.schemas.connections import (
    ConnectionWriteRequest,
    ProjectPage,
    ProjectWriteRequest,
)
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborNotFoundError,
    HarborPreconditionFailedError,
    HarborUnavailableError,
    HarborValidationError,
)
from harborrag_core.domain.member import Role
from harborrag_core.domain.project import Project
from harborrag_core.testing.api_key_fakes import FakeKnownTenants
from harborrag_runtime.application.control_plane.projects import ProjectService
from harborrag_runtime.testing.connection_fakes import connection_world

pytestmark = pytest.mark.unit

_REF = ConnectionRef("engineering", "jira-main")
_BODY = ConnectionWriteRequest(
    source_type="jira",
    name="Engineering Jira",
    credentials={
        "base_url": "https://example.atlassian.net",
        "email": "bot@example.com",
        "api_token": "demo-token-sentinel-0001",
    },
    config={"jql": "project = DEMO"},
)
_DEMO = ProjectWriteRequest(project_name="DEMO", project_description="Demo tickets")


class _AdminApp(MockAppService):
    """Mock app service carrying real connection and project services over fakes."""

    def __init__(self) -> None:
        super().__init__()
        world = connection_world(
            [Project(id="engineering", name="Engineering", collection="eng", tenant_id="acme")]
        )
        self.connection_service = world.service
        self.project_service = ProjectService(
            control_plane=lambda: world.control_plane,
            runs=world.service._runs,
            connections=world.service,
        )
        self.asked: list[str] = []

    async def tenant_has_data(self, tenant_id: str) -> bool:
        self.asked.append(tenant_id)
        return tenant_id == "acme"


def _scope(role: Role = "editor", tenant_id: str = "acme") -> Scope:
    """Build a scope for a principal with ``role`` that holds only the ``acme`` tenant."""
    return Scope(Principal("u_demo", role, frozenset({"acme"})), tenant_id)


@pytest.fixture
def operations() -> LocalOperations:
    """Local operations over a mock app with real connection and project services."""
    return LocalOperations(_AdminApp())


@pytest.mark.asyncio
async def test_put_connection_creates_once_and_tags_each_revision(
    operations: LocalOperations,
) -> None:
    """A connection is created once and every revision carries its entity tag."""
    created = await operations.put_connection(
        _scope(), _REF, _BODY, if_match=None, if_none_match="*"
    )
    with pytest.raises(HarborPreconditionFailedError):
        await operations.put_connection(_scope(), _REF, _BODY, if_match=None, if_none_match="*")
    with pytest.raises(HarborPreconditionFailedError):
        await operations.put_connection(
            _scope(), _REF, _BODY, if_match='W/"rev-9"', if_none_match=None
        )
    read = await operations.get_connection(_scope(), _REF)

    assert isinstance(created, Saved)
    assert (created.created, created.etag) == (True, 'W/"rev-1"')
    assert created.body.connection_ref == "engineering/jira-main"
    assert created.body.created_by == "u_demo"
    assert isinstance(read, Tagged)
    assert read.etag == created.etag
    assert read.body.connection_ref == "engineering/jira-main"
    assert "sentinel" not in read.body.model_dump_json()


@pytest.mark.asyncio
async def test_a_reader_may_not_list_connections(operations: LocalOperations) -> None:
    """A reader is refused with a plain 403."""
    with pytest.raises(HarborAuthError) as refused:
        await operations.list_connections(
            _scope("reader"),
            project_id=None,
            source_type=None,
            status=None,
            scheduled=None,
            limit=20,
            cursor=None,
        )

    assert type(refused.value) is HarborAuthError
    assert refused.value.forbidden is True


@pytest.mark.asyncio
async def test_a_tenant_the_credential_does_not_hold_looks_missing(
    operations: LocalOperations,
) -> None:
    """A tenant the principal does not hold looks like one that does not exist."""
    with pytest.raises(HarborNotFoundError, match="^not found$"):
        await operations.list_connections(
            _scope("owner", tenant_id="DEFAULT"),
            project_id=None,
            source_type=None,
            status=None,
            scheduled=None,
            limit=20,
            cursor=None,
        )


@pytest.mark.asyncio
async def test_put_project_maps_the_request_names_onto_the_service(
    operations: LocalOperations,
) -> None:
    """The request body names map onto the project service's fields."""
    saved = await operations.put_project(
        _scope("admin"), "demo", _DEMO, if_match=None, if_none_match=None
    )
    read = await operations.get_project(_scope("admin"), "demo")

    assert (saved.created, saved.etag) == (True, 'W/"rev-1"')
    assert (read.body.project_name, read.body.project_description) == ("DEMO", "Demo tickets")
    assert read.etag == saved.etag


@pytest.mark.asyncio
async def test_list_projects_wraps_each_service_page(operations: LocalOperations) -> None:
    """A project page keeps its items and next cursor."""
    await operations.put_project(_scope("admin"), "demo", _DEMO, if_match=None, if_none_match=None)

    first = await operations.list_projects(_scope("admin"), q=None, limit=1, cursor=None)
    rest = await operations.list_projects(
        _scope("admin"), q=None, limit=1, cursor=first.next_cursor
    )

    assert isinstance(first, ProjectPage)
    assert [project.project_id for project in first.items] == ["demo"]
    assert first.next_cursor is not None
    assert [project.project_id for project in rest.items] == ["engineering"]
    assert rest.next_cursor is None


@pytest.mark.asyncio
async def test_an_unknown_source_type_category_is_a_validation_error(
    operations: LocalOperations,
) -> None:
    """An unknown source type category is a validation error naming the field."""
    with pytest.raises(HarborValidationError) as caught:
        await operations.list_source_types(_scope(), category="chat")

    assert caught.value.details == {"field": "category"}


@pytest.mark.asyncio
async def test_deleting_an_empty_project_starts_no_job(operations: LocalOperations) -> None:
    """Deleting a project with no data returns no job."""
    await operations.put_project(_scope("admin"), "demo", _DEMO, if_match=None, if_none_match=None)

    assert await operations.delete_project(_scope("admin"), "demo", cascade=False) is None


@pytest.mark.asyncio
async def test_tenant_has_data_asks_the_application_service_about_the_tenant() -> None:
    """The tenant data question goes to the application service."""
    app = _AdminApp()

    assert await LocalOperations(app).tenant_has_data("acme") is True
    assert await LocalOperations(app).tenant_has_data("new") is False
    assert app.asked == ["acme", "new"]


@pytest.mark.asyncio
async def test_tenants_with_data_lists_each_tenant_once_in_code_point_order() -> None:
    """Each tenant with projects is listed once, in code point order."""
    from harborrag_runtime.application.control_plane.tenants import tenants_with_data

    world = connection_world(
        [
            Project(id="a", name="A", collection="a", tenant_id="acme"),
            Project(id="b", name="B", collection="b", tenant_id="acme"),
            Project(id="c", name="C", collection="c", tenant_id="DEFAULT"),
        ]
    )

    assert await tenants_with_data(world.control_plane) == ["DEFAULT", "acme"]


@pytest.mark.acl
@pytest.mark.asyncio
@pytest.mark.parametrize(("known", "found"), [({"*", "acme"}, True), ({"acme"}, False)])
async def test_wildcard_rows_are_looked_up_by_the_stored_tenant_id(
    known: set[str], *, found: bool
) -> None:
    """Rows in tenant ``*`` are found by the stored ID, which no listing returns."""
    from harborrag_runtime.application.control_plane.tenants import wildcard_tenant_has_rows

    world = connection_world([])
    control_plane = replace(world.control_plane, known_tenants=FakeKnownTenants(known=known))

    assert await wildcard_tenant_has_rows(control_plane) is found


@pytest.mark.acl
@pytest.mark.asyncio
async def test_wildcard_rows_without_a_tenant_lookup_are_an_error() -> None:
    """A control plane without the lookup raises, as a "no" would read as a clean database."""
    from harborrag_runtime.application.control_plane.tenants import wildcard_tenant_has_rows

    with pytest.raises(HarborUnavailableError):
        await wildcard_tenant_has_rows(connection_world([]).control_plane)
