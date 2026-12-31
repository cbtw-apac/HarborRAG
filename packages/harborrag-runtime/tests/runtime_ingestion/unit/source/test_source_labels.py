"""A connection's access labels are resolved at submission and carried by the prepared run."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from harborrag_core.contracts.errors import MappingGap, SourceMappingError
from harborrag_core.domain.connection import Connection, ConnectionStatus
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.run_contracts import SourceSubmission
from harborrag_core.testing.control_plane_fakes import (
    FakeConnectionRepository,
    FakeConnectionRevisionRepository,
    FakeProjectRepository,
)
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.execution.source_submission import prepare_source_submission
from harborrag_runtime.ingestion.connections import (
    ConnectionNotFoundError,
    ConnectionResolver,
    SourceLabelResolver,
)
from runtime_ingestion.connection_support import (
    connection_row,
    label_resolver,
    project_row,
    resolved_connection,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "tenant-1"
OTHER_TENANT = "tenant-2"
SOURCE_KEY = "docs"


class _TenantBlindConnections(FakeConnectionRepository):
    """Connection store whose source-key lookup ignores the tenant it is asked for."""

    async def get_by_source_key(self, *, tenant_id: str, source_key: str) -> Connection | None:
        """Return the first live row holding ``source_key`` in any tenant."""
        del tenant_id
        rows, _ = await self.list(tenant_ids=None)
        return next((row for row in rows if row.source_key == source_key), None)


async def _stored(connections: FakeConnectionRepository, *, tenant_id: str = TENANT) -> Connection:
    """Store a local connection under ``SOURCE_KEY`` and return the stored row."""
    stored, _ = await connections.put(
        connection_row("local", tenant_id=tenant_id, config={"source_path": "/data/sources"})
    )
    return stored


def _projects(*, tenant_id: str = TENANT) -> FakeProjectRepository:
    """Return a project store holding the ``default`` project in ``tenant_id``."""
    project = project_row(tenant_id=tenant_id)
    return FakeProjectRepository({project.id: project})


def _settings(tmp_path: Path) -> RuntimeSettings:
    """Return settings whose parser catalog is a minimal file under ``tmp_path``."""
    parsers = tmp_path / "parsers.yaml"
    parsers.write_text("version: 1\nparsers: {}\n", encoding="utf-8")
    return RuntimeSettings(parser_config_path=parsers)


def _submission(*, tenant_id: str = TENANT) -> SourceSubmission:
    """Return a submission of run ``run-1`` for ``SOURCE_KEY``."""
    return SourceSubmission(
        task_id="run-1", tenant_id=tenant_id, connector_name=SOURCE_KEY, connection_id=SOURCE_KEY
    )


@pytest.mark.asyncio
async def test_resolver_returns_sources_id_and_projects_id() -> None:
    """The labels are the tenant, ``projects.id`` and ``sources.id``, never the source key.

    Mutant killed: ``labels_for`` builds the source label from the connection's
    ``source_key`` instead of calling ``source_labels_for``.
    """
    connections = FakeConnectionRepository()
    stored = await _stored(connections)
    labels = SourceLabelResolver(connections, _projects())

    resolved = await ConnectionResolver(
        connections, FakeConnectionRevisionRepository(), labels=labels
    ).resolve(tenant_id=TENANT, source_key=SOURCE_KEY)

    expected = SourceLabels(TENANT, "default", stored.id)
    assert stored.id != stored.source_key
    assert await labels.resolve(tenant_id=TENANT, source_key=SOURCE_KEY) == expected
    assert resolved.labels == expected


@pytest.mark.asyncio
async def test_cross_tenant_project_fails_at_submission_and_saves_no_snapshot() -> None:
    """A connection whose project sits in another tenant is refused before any write.

    Mutant killed: the label check moved after ``revisions.save``, or dropped.
    """
    connections, revisions = FakeConnectionRepository(), FakeConnectionRevisionRepository()
    await _stored(connections)
    resolver = ConnectionResolver(
        connections,
        revisions,
        labels=label_resolver(connections, _projects(tenant_id=OTHER_TENANT)),
    )

    with pytest.raises(SourceMappingError) as raised:
        await resolver.resolve(tenant_id=TENANT, source_key=SOURCE_KEY)

    assert raised.value.gap is MappingGap.PROJECT_IN_OTHER_TENANT
    assert revisions.revisions == {}


@pytest.mark.asyncio
async def test_missing_project_fails_at_submission() -> None:
    """A connection whose project does not exist is refused before any write.

    Mutant killed: the label check dropped from ``resolve_connection``.
    """
    connections, revisions = FakeConnectionRepository(), FakeConnectionRevisionRepository()
    await _stored(connections)
    resolver = ConnectionResolver(
        connections, revisions, labels=label_resolver(connections, FakeProjectRepository())
    )

    with pytest.raises(SourceMappingError) as raised:
        await resolver.resolve(tenant_id=TENANT, source_key=SOURCE_KEY)

    assert raised.value.gap is MappingGap.PROJECT_MISSING
    assert revisions.revisions == {}


@pytest.mark.asyncio
async def test_resolve_of_unknown_source_key_is_source_missing() -> None:
    """A source key with no live connection maps to no labels.

    Mutant killed: the missing-row branch of ``resolve`` removed, which fails with
    ``AttributeError`` instead of the mapping gap.
    """
    connections = FakeConnectionRepository()

    with pytest.raises(SourceMappingError) as raised:
        await label_resolver(connections).resolve(tenant_id=TENANT, source_key="missing")

    assert raised.value.gap is MappingGap.SOURCE_MISSING


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["deleted", "deleting"])
async def test_labels_for_refuses_a_retired_connection(status: ConnectionStatus) -> None:
    """A deleted or deleting connection maps to no labels, even when passed in directly.

    Mutant killed: the retired-status guard removed from ``labels_for``.
    """
    connections = FakeConnectionRepository()
    retired = replace(await _stored(connections), status=status)

    with pytest.raises(SourceMappingError) as raised:
        await label_resolver(connections).labels_for(retired)

    assert raised.value.gap is MappingGap.SOURCE_MISSING


@pytest.mark.asyncio
async def test_resolve_connection_of_a_deleted_connection_saves_no_snapshot() -> None:
    """A deleted connection handed to the resolver is refused before its snapshot is saved.

    Mutant killed: the retired-status guard removed from ``labels_for``, which lets the
    deleted connection reach ``revisions.save``.
    """
    connections, revisions = FakeConnectionRepository(), FakeConnectionRevisionRepository()
    deleted = replace(await _stored(connections), status="deleted")
    resolver = ConnectionResolver(connections, revisions, labels=label_resolver(connections))

    with pytest.raises(SourceMappingError) as raised:
        await resolver.resolve_connection(deleted)

    assert raised.value.gap is MappingGap.SOURCE_MISSING
    assert revisions.revisions == {}


@pytest.mark.asyncio
async def test_resolve_of_a_deleted_connection_is_source_missing() -> None:
    """A connection deleted without purge keeps its row but resolves to no labels.

    Mutant killed: the lookup switched to one that keeps deleted rows, together with
    the retired-status guard removed from ``labels_for``. Either one alone is still
    refused by the other.
    """
    connections = FakeConnectionRepository()
    await _stored(connections)
    await connections.set_status(tenant_id=TENANT, source_key=SOURCE_KEY, status="deleted")

    with pytest.raises(SourceMappingError) as raised:
        await label_resolver(connections).resolve(tenant_id=TENANT, source_key=SOURCE_KEY)

    assert raised.value.gap is MappingGap.SOURCE_MISSING


@pytest.mark.asyncio
async def test_resolve_of_another_tenants_source_key_is_source_missing() -> None:
    """A source key that only another tenant holds maps to no labels for this tenant.

    Mutant killed: the source key looked up without the requested tenant, together with
    the tenant check on the looked-up row removed. Either one alone is still refused by
    the other.
    """
    connections = FakeConnectionRepository()
    await _stored(connections, tenant_id=OTHER_TENANT)
    labels = label_resolver(connections, _projects(tenant_id=OTHER_TENANT))

    with pytest.raises(SourceMappingError) as raised:
        await labels.resolve(tenant_id=TENANT, source_key=SOURCE_KEY)

    assert raised.value.gap is MappingGap.SOURCE_MISSING


@pytest.mark.asyncio
async def test_resolve_refuses_a_row_of_another_tenant_from_the_store() -> None:
    """A store that returns another tenant's row still yields no labels for this tenant.

    Mutant killed: the tenant check on the looked-up row removed from ``resolve``.
    """
    connections = _TenantBlindConnections()
    await _stored(connections, tenant_id=OTHER_TENANT)
    labels = label_resolver(connections, _projects(tenant_id=OTHER_TENANT))

    with pytest.raises(SourceMappingError) as raised:
        await labels.resolve(tenant_id=TENANT, source_key=SOURCE_KEY)

    assert raised.value.gap is MappingGap.SOURCE_MISSING


@pytest.mark.asyncio
async def test_connection_resolver_refuses_a_row_of_another_tenant_from_the_store() -> None:
    """A store that returns another tenant's row answers not found, before any snapshot.

    Mutant killed: the tenant check on the looked-up row removed from
    ``ConnectionResolver.resolve``. The run would then carry the other tenant's labels
    and save that tenant's snapshot.
    """
    connections, revisions = _TenantBlindConnections(), FakeConnectionRevisionRepository()
    await _stored(connections, tenant_id=OTHER_TENANT)
    resolver = ConnectionResolver(
        connections,
        revisions,
        labels=label_resolver(connections, _projects(tenant_id=OTHER_TENANT)),
    )

    with pytest.raises(ConnectionNotFoundError):
        await resolver.resolve(tenant_id=TENANT, source_key=SOURCE_KEY)

    assert revisions.revisions == {}


def test_prepared_submission_carries_the_resolved_labels(tmp_path: Path) -> None:
    """The prepared run carries the labels its connection resolved to.

    Mutant killed: ``prepare_source_submission`` does not copy the labels, so every
    run would fail at discovery.
    """
    connection = resolved_connection("local", config={"source_path": str(tmp_path)})

    prepared = prepare_source_submission(_settings(tmp_path), _submission(), connection=connection)

    assert prepared.labels == connection.labels
    assert prepared.labels is not None
    assert prepared.labels.tenant_id == prepared.tenant_id


def test_prepared_submission_rejects_labels_of_another_tenant(tmp_path: Path) -> None:
    """A run is never prepared with another tenant's labels.

    Mutant killed: the tenant check removed from ``PreparedSourceSubmission.__post_init__``.
    """
    connection = resolved_connection(
        "local",
        config={"source_path": str(tmp_path)},
        labels=SourceLabels(OTHER_TENANT, "default", "src_other"),
    )

    with pytest.raises(ValueError, match="tenant"):
        prepare_source_submission(_settings(tmp_path), _submission(), connection=connection)
    with pytest.raises(ValueError, match="tenant"):
        replace(
            prepare_source_submission(
                _settings(tmp_path),
                _submission(tenant_id=OTHER_TENANT),
                connection=connection,
            ),
            tenant_id=TENANT,
        )
