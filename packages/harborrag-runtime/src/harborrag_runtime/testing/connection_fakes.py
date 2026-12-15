"""In-memory doubles for the connection and project service tests.

Test support only: nothing in production imports this module.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from harborrag_adapters.connectors.policies.network import DestinationPolicy
from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError, HarborConflictError
from harborrag_core.domain.project import Project
from harborrag_core.domain.settings import WorkspaceSettings
from harborrag_core.ingestion import IngestionTask, IngestionTaskState, TaskDocumentPage, TaskPage
from harborrag_core.schemas.ids import GrantId, ProjectId, SourceId, TenantId
from harborrag_core.security import AccessContext
from harborrag_core.testing.control_plane_fakes import (
    FakeActivityRepository,
    FakeConnectionRepository,
    FakeConnectionRevisionRepository,
    FakeGraphConflictRepository,
    FakeJobRepository,
    FakeLeaseRepository,
    FakeMemberRepository,
    FakePendingEffectRepository,
    FakeProjectRepository,
    FakeProviderRepository,
    FakeSettingsRepository,
)
from harborrag_core.testing.fakes import FakeSecrets
from harborrag_engine.control_plane.connection_views import IngestionLinks
from harborrag_engine.ingestion.models import IngestionCreateCommand
from harborrag_engine.ingestion.operations import IngestionOperations
from harborrag_runtime.application.control_plane.connection_models import (
    ConnectionKey,
    ConnectionWrite,
    GrantsNaming,
)
from harborrag_runtime.application.control_plane.connections import ConnectionService
from harborrag_runtime.composition import ControlPlaneRepositories
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory

CONNECTION_KEY = ConnectionKey(tenant_id="acme", project_id="demo", connection_id="demo-tickets")
JIRA_WRITE = ConnectionWrite(
    source_type="jira",
    name="DEMO tickets",
    credentials={
        "base_url": "https://acme.atlassian.net",
        "email": "bot@acme.com",
        "api_token": "ATATT3xFfGF0-sentinel-9f2c",
    },
    config={"jql": "project = DEMO"},
)


@dataclass
class Runs:
    """In-memory ingestion runs keyed by connection, with scripted source grants.

    Attributes:
        active: The run reported as active for any connection.
        tasks: Stored runs by task ID.
        counts: Scripted progress counts by task ID.
        failure_stages: Scripted failure counts per stage, by task ID.
        progress_calls: Task IDs whose progress was read one by one.
        batch_calls: Task ID batches whose progress was read together.
        scopes: Scripted source scopes by connection.
        readable: Source scopes each principal may read.
        over_budget: Refuse every grant read as the store does past its enumeration budget.
        grant_requests: Every access context a grant read asked about.
    """

    active: IngestionTask | None = None
    tasks: dict[str, IngestionTask] = field(default_factory=dict)
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    failure_stages: dict[str, dict[str, int]] = field(default_factory=dict)
    progress_calls: list[str] = field(default_factory=list)
    batch_calls: list[tuple[str, ...]] = field(default_factory=list)
    scopes: dict[str, list[str]] = field(default_factory=dict)
    readable: dict[str, tuple[str, ...]] = field(default_factory=dict)
    over_budget: bool = False
    grant_requests: list[AccessContext] = field(default_factory=list)

    async def allowed_source_scope_ids(
        self, tenant_id: str, *, access: AccessContext, limit: int = 10000
    ) -> tuple[str, ...]:
        """Return the principal's scripted scopes, or refuse past the budget."""
        self.grant_requests.append(access)
        if self.over_budget:
            raise HarborConflictError("authorized source enumeration exceeds the configured budget")
        return self.readable.get(access.principal_id, ())

    async def latest_for_connection(
        self, *, tenant_id: str, connection_id: str
    ) -> IngestionTask | None:
        """Return the scripted active ingestion."""
        return self.active

    async def active_for_connection(
        self, *, tenant_id: str, connection_id: str
    ) -> IngestionTask | None:
        """Return the scripted active ingestion."""
        return self.active

    async def connection_document_count(self, *, tenant_id: str, connection_id: str) -> int:
        """Return a fixed document count."""
        return 7

    async def get(self, task_id: str) -> IngestionTask | None:
        """Return the stored task, or None."""
        return self.tasks.get(task_id)

    async def progress(self, task_id: str) -> dict[str, int]:
        """Return the scripted progress and remember the call."""
        self.progress_calls.append(task_id)
        return self.counts.get(task_id, {"published": 1})

    async def progress_for_tasks(self, task_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        """Return the scripted progress per task and remember the call."""
        self.batch_calls.append(tuple(task_ids))
        return {task_id: self.counts.get(task_id, {"published": 1}) for task_id in task_ids}

    async def failure_stages_for_tasks(self, task_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        """Return the scripted failure steps of the tasks that have any."""
        return {
            task_id: self.failure_stages[task_id]
            for task_id in task_ids
            if task_id in self.failure_stages
        }

    async def source_scope_ids_by_connection(
        self, *, tenant_id: str, connection_ids: Sequence[str]
    ) -> dict[str, list[str]]:
        """Return the scripted source scopes of each connection, ``[]`` for none."""
        return {
            connection_id: self.scopes.get(connection_id, []) for connection_id in connection_ids
        }

    async def list_tasks(self, **_filters: object) -> TaskPage:
        """Return every stored task as one page."""
        return TaskPage(tuple(self.tasks.values()), has_more=False)

    async def source_keys(self, *, tenant_id: str) -> frozenset[str]:
        """Return the source key every stored task of the tenant names."""
        return frozenset(
            str(task.request.get("connection_id"))
            for task in self.tasks.values()
            if task.request.get("tenant_id") == tenant_id
        )

    async def document_results_page(self, task_id: str, **_filters: object) -> TaskDocumentPage:
        """Return an empty document page."""
        return TaskDocumentPage((), has_more=False)


@dataclass
class Submitter:
    """Records submitted ingestions and registers them as pending tasks."""

    runs: Runs
    commands: list[IngestionCreateCommand] = field(default_factory=list)
    ended: set[str] = field(default_factory=set)

    async def submit(
        self, command: IngestionCreateCommand, *, idempotency_key: str | None
    ) -> dict[str, object]:
        """Record the command and return a running task."""
        self.commands.append(command)
        task_id = f"ing_{len(self.commands)}"
        self.runs.tasks[task_id] = running_task(
            task_id,
            force=command.force_reprocess,
            actor=command.actor,
            actor_type=command.actor_type,
        )
        return {"task_id": task_id, "status": "PENDING"}

    async def settle_if_ended(self, task_id: str) -> bool:
        """End a run listed in ``ended``, as one whose workflow closed unrecorded."""
        if task_id not in self.ended:
            return False
        if self.runs.active is not None and self.runs.active.task_id == task_id:
            self.runs.active = None
        return True


@dataclass
class Removal:
    """Removal double that can fail once."""

    fail: bool = False
    calls: list[dict[str, object]] = field(default_factory=list)

    async def remove(self, **kwargs: object) -> None:
        """Record the call; fail once when configured to."""
        self.calls.append(kwargs)
        if self.fail:
            self.fail = False
            raise RuntimeError("vector store down")


@dataclass
class GrantsNamingStub:
    """Answers ``grants_naming`` from a table and records each question.

    Attributes:
        named: Grant IDs by project and source; a source of ``None`` is the whole project.
        calls: Each question asked, as project, source.
        fail: When true, every call raises ``HarborAuthorizationUnavailableError``.
    """

    named: dict[tuple[str, str | None], tuple[GrantId, ...]] = field(default_factory=dict)
    calls: list[tuple[str, str | None]] = field(default_factory=list)
    fail: bool = False

    async def __call__(
        self, tenant_id: TenantId, *, project_id: ProjectId, source_id: SourceId | None = None
    ) -> tuple[GrantId, ...]:
        """Record the question and return what ``named`` holds for it."""
        del tenant_id
        self.calls.append((project_id, source_id))
        if self.fail:
            raise HarborAuthorizationUnavailableError("access store unavailable")
        return self.named.get((project_id, source_id), ())


def running_task(
    task_id: str,
    status: IngestionTaskState = IngestionTaskState.PENDING,
    *,
    force: bool = False,
    actor: str | None = None,
    actor_type: str | None = None,
) -> IngestionTask:
    """Build an ingestion task for the sample connection in the given state."""
    return IngestionTask(
        task_id=task_id,
        source_scope_id="scope-1",
        status=status,
        request={
            "tenant_id": "acme",
            "connection_id": "demo/demo-tickets",
            "force_reprocess": force,
            **({"actor": actor, "actor_type": actor_type or "user"} if actor else {}),
        },
    )


@dataclass
class ConnectionWorld:
    """A ``ConnectionService`` over fakes, with the doubles it was built from.

    Args:
        service: The service under test.
        control_plane: Its in-memory repositories.
        secrets: Its secret store.
        runs: Its run registry.
        submitter: What it starts ingestions with.
        removal: What it removes a connection's data with.
        schedule_removals: The connections whose schedules it removed, in order.
    """

    service: ConnectionService
    control_plane: ControlPlaneRepositories
    secrets: FakeSecrets
    runs: Runs
    submitter: Submitter
    removal: Removal
    schedule_removals: list[ConnectionKey] = field(default_factory=list)

    @property
    def operations(self) -> IngestionOperations:
        """Run reads over the world's connections and runs."""

        async def provide_runs() -> Runs:
            return self.runs

        return IngestionOperations(
            connections=lambda: self.control_plane.connections,
            runs=provide_runs,
            links=IngestionLinks(None, "default", None),
            actions=self.submitter,  # type: ignore[arg-type]
        )


def fake_control_plane(projects: list[Project], secrets: FakeSecrets) -> ControlPlaneRepositories:
    """Control-plane repositories over in-memory fakes."""
    return ControlPlaneRepositories(
        projects=FakeProjectRepository({project.id: project for project in projects}),
        connections=FakeConnectionRepository(),
        jobs=FakeJobRepository(),
        activity=FakeActivityRepository(),
        settings=FakeSettingsRepository(WorkspaceSettings(tenant_id="acme")),
        providers=FakeProviderRepository(),
        members=FakeMemberRepository(),
        conversation_memory=InMemoryConversationMemory(),
        secrets=secrets,
        pending_effects=FakePendingEffectRepository(),
        leases=FakeLeaseRepository(),
        graph_conflicts=FakeGraphConflictRepository(),
        connection_revisions=FakeConnectionRevisionRepository(),
    )


def connection_world(
    projects: list[Project],
    *,
    settings: RuntimeSettings | None = None,
    grants_naming: GrantsNaming | None = None,
) -> ConnectionWorld:
    """Build a ``ConnectionService`` over fakes, with its doubles exposed.

    Args:
        projects: Projects the control plane holds.
        settings: Settings that choose each tenant's corpus mode; the defaults when ``None``.
        grants_naming: Names the grants on a source; ``None`` skips the check.

    Returns:
        The service with its control plane, secrets and doubles.
    """
    secrets = FakeSecrets()
    runs = Runs()
    removal = Removal()
    submitter = Submitter(runs)
    control_plane = fake_control_plane(projects, secrets)
    schedule_removals: list[ConnectionKey] = []

    async def provide_runs() -> Runs:
        return runs

    async def remove_schedules(key: ConnectionKey) -> None:
        schedule_removals.append(key)

    service = ConnectionService(
        control_plane=lambda: control_plane,
        runs=provide_runs,
        ingestions=submitter,
        removal=lambda: removal,  # type: ignore[arg-type,return-value]
        destination_policy=DestinationPolicy(),
        instance_id="test",
        settings=settings or RuntimeSettings(),
        grants_naming=grants_naming,
        schedule_removal=remove_schedules,
    )
    return ConnectionWorld(
        service, control_plane, secrets, runs, submitter, removal, schedule_removals
    )
