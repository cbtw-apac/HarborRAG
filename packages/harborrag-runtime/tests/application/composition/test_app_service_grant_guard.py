"""The composed service asks the access store before a delete that access grants forbid."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from harborrag_core.contracts.errors import HarborInUseError
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.project import Project
from harborrag_core.schemas.ids import new_grant_id
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_runtime.application.composition.service import AppService
from harborrag_runtime.composition import CompositionRoot
from harborrag_runtime.testing.connection_fakes import (
    CONNECTION_KEY,
    GrantsNamingStub,
    fake_control_plane,
)

from ..application_fixtures import FakeComposition

pytestmark = [pytest.mark.unit, pytest.mark.acl]


@pytest.mark.asyncio
async def test_the_composed_service_refuses_deletes_that_a_grant_forbids() -> None:
    """The project and the connection service both ask the access store of the control plane.

    Kills the mutants that compose either service without the lookup: its delete then drops
    the data before the grant's foreign key refuses the row.
    """
    grants = GrantsNamingStub()
    project = Project(id="demo", name="DEMO", collection="demo", tenant_id="acme")
    control_plane = replace(
        fake_control_plane([project], FakeSecrets()),
        access_admin=SimpleNamespace(grants_naming=grants),
    )
    connection, _ = await control_plane.connections.put(
        Connection(
            id="source-1",
            tenant_id=CONNECTION_KEY.tenant_id,
            project_id=CONNECTION_KEY.project_id,
            connection_id=CONNECTION_KEY.connection_id,
            source_key="demo/demo-tickets",
            source_type="jira",
            name="DEMO tickets",
        )
    )
    on_project, on_connection = new_grant_id(), new_grant_id()
    grants.named = {("demo", None): (on_project,), ("demo", connection.id): (on_connection,)}
    service = AppService(CompositionRoot(control_plane=control_plane, mode="test"))

    with pytest.raises(HarborInUseError) as project_delete:
        await service.project_service.delete(
            tenant_id="acme", project_id="demo", actor="u", cascade=True
        )
    with pytest.raises(HarborInUseError) as purge:
        await service.connection_service.delete(CONNECTION_KEY, actor="u", purge=True)

    assert project_delete.value.details == {"grant_ids": [on_project]}
    assert purge.value.details == {"grant_ids": [on_connection]}


def test_a_control_plane_without_the_access_store_field_is_refused() -> None:
    """A renamed field stops the composition instead of the grant check.

    Kills the mutant that looks the field up by its name and takes a missing one for a
    deployment without grants: every delete is then allowed.
    """
    composition = FakeComposition({"runtime": {"ready": True}})
    composition.control_plane = SimpleNamespace()  # type: ignore[assignment]  # lacks every field

    with pytest.raises(AttributeError, match="access_admin"):
        AppService(composition)  # type: ignore[arg-type]  # a composition double
