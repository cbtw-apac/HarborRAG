"""A stored connection and a recording runtime for tests of source discovery."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast

from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.testing.control_plane_fakes import (
    FakeConnectionRepository,
    FakeProjectRepository,
)
from harborrag_runtime.ingestion.connections import ConnectionHealth, SourceLabelResolver
from harborrag_runtime.temporal.ingestion_activities import IngestionActivities
from runtime_ingestion.connection_support import (
    CountingLabelResolver,
    connection_row,
    project_row,
)

TENANT = "default"
OTHER_TENANT = "tenant-b"
SOURCE_KEY = "local-docs"
DEFAULT_PROJECT = "default"


@dataclass(frozen=True)
class StoredMapping:
    """The ``local-docs`` connection, its project, and the labels a run was submitted with.

    Attributes:
        resolver: The worker's label resolver over the stored rows.
        projects: The stored projects, which a test may move to another tenant.
        submitted: The labels the connection mapped to at submission.
    """

    resolver: CountingLabelResolver
    projects: FakeProjectRepository
    submitted: SourceLabels

    def move_project_to(self, tenant_id: str) -> None:
        """Store the connection's project under ``tenant_id`` after the run was submitted."""
        self.projects.projects[DEFAULT_PROJECT] = project_row(tenant_id=tenant_id)


async def stored_mapping() -> StoredMapping:
    """Store the connection and its project, and submit a run, counting no lookup yet."""
    connections = FakeConnectionRepository()
    await connections.put(
        connection_row(
            "local",
            tenant_id=TENANT,
            connection_id=SOURCE_KEY,
            config={"source_path": "/data/sources"},
        )
    )
    projects = FakeProjectRepository({DEFAULT_PROJECT: project_row(tenant_id=TENANT)})
    resolver = CountingLabelResolver(connections, projects)
    submitted = await resolver.resolve(tenant_id=TENANT, source_key=SOURCE_KEY)
    resolver.lookups = 0
    return StoredMapping(resolver, projects, submitted)


class PlanProbe:
    """Source plan store that records a lookup and fails the run that made it."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def find(self, **kwargs: object) -> None:
        """Record the lookup, then fail: a refused run must not reach its plan."""
        del kwargs
        self.calls.append("find")
        raise AssertionError("discovery looked up the source plan")


class RecordedSources:
    """Source stage double that records every operation called on it."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def require_expected_processing(self, processing: object, run_settings: object) -> None:
        """Accept any processing profile; the real check is synchronous."""
        del processing, run_settings

    def __getattr__(self, name: str) -> Callable[..., Awaitable[None]]:
        """Return an operation that records its name."""

        async def operation(*args: object, **kwargs: object) -> None:
            del args, kwargs
            self.calls.append(name)

        return operation


class _NoObservability:
    """Observability double that passes every boundary through unchanged."""

    @contextmanager
    def boundary(self, name: str) -> Iterator[None]:
        """Enter the boundary named ``name`` without recording it."""
        del name
        yield


class RecordingRun:
    """Activities over a runtime that records every call discovery makes.

    Reaching the plan store or the connector fails the run with an ``AssertionError``.

    Args:
        labels: The label resolver the worker holds, or ``None`` for a worker without one.
        observed: Pass errors through unchanged when ``False``; translate them at the
            real Temporal boundary when ``True``.
    """

    def __init__(self, labels: SourceLabelResolver | None, *, observed: bool = False) -> None:
        self.connector_calls: list[dict[str, object]] = []
        self.plans = PlanProbe()
        self.sources = RecordedSources()
        runtime = SimpleNamespace(
            source_labels=labels,
            source_plans=self.plans,
            sources=self.sources,
            connector=self._connector,
            connection_health=ConnectionHealth(None),
        )
        self.activities = IngestionActivities(cast(Any, runtime))
        if not observed:
            self.activities._observability = cast(Any, _NoObservability())

    async def _connector(self, **kwargs: object) -> object:
        """Record that the run's connector was built, then fail the run."""
        self.connector_calls.append(kwargs)
        raise AssertionError("discovery built the run's connector")

    def assert_untouched(self) -> None:
        """Assert discovery built no connector, read no plan and recorded nothing."""
        assert self.connector_calls == []
        assert self.plans.calls == []
        assert self.sources.calls == []
