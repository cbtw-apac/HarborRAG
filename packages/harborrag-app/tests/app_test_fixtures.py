"""Application-layer test doubles kept outside the production package."""

from __future__ import annotations

from collections.abc import Mapping

from app_test_ingestion import IngestionServiceFixture
from app_test_retrieval_records import retrieval_payload
from app_test_schedules import FakeScheduleService

from harborrag_core.domain.identity import DEFAULT_USER
from harborrag_core.testing.control_plane_fakes import FakePendingEffectRepository
from harborrag_engine.ingestion.models import IngestionCreateCommand
from harborrag_runtime.application import AppResponse, BaseAppService
from harborrag_runtime.application.chat import ChatClientMixin
from harborrag_runtime.application.memory import MemoryAdminClientMixin
from harborrag_runtime.application.search import SearchClientMixin
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.memory.administration import MemoryAdministrationService
from harborrag_runtime.memory.directory import ConversationDirectoryService
from harborrag_runtime.memory.tiers.in_memory import InMemoryConversationMemory
from harborrag_runtime.sdk import RetrievalLane, RetrievalMode
from harborrag_runtime.testing.chat_fakes import FakeRuntime
from harborrag_runtime.testing.chat_service_double import ChatServiceFixture
from harborrag_runtime.testing.memory_fakes import FakeMemoryIndex, FakeMemoryStore


class MockAppService(
    ChatServiceFixture,
    ChatClientMixin,
    SearchClientMixin,
    IngestionServiceFixture,
    MemoryAdminClientMixin,
    BaseAppService,
):
    """The application service over in-memory doubles, for route and CLI tests.

    ``conversation_sessions`` holds ``(tenant, principal, user, session_id)`` because a
    conversation belongs to the end user. Long-term memory administration runs against the
    real service over in-memory doubles, so route tests exercise production visibility.
    """

    def __init__(self) -> None:
        self.submissions: list[IngestionCreateCommand] = []
        self.idempotency: dict[str, str] = {}
        self.direct_runs: list[dict[str, object]] = []
        self.retrieval_calls: list[dict[str, object]] = []
        self.known_projects: set[str] = {"proj-1"}
        self.tenant_projects: dict[str, set[str]] = {}
        self.conversation_sessions: set[tuple[str, str, str, str]] = set()
        self.memory_store = FakeMemoryStore()
        self.memory_index = FakeMemoryIndex()
        self.conversations = InMemoryConversationMemory()
        self.pending_effects = FakePendingEffectRepository()
        self.schedule_service = FakeScheduleService()
        self._memory_admin = MemoryAdministrationService(
            conversations=self.conversations,
            memories=self.memory_store,  # type: ignore[arg-type]
            index=self.memory_index,  # type: ignore[arg-type]
            pending_effects=self.pending_effects,
        )
        self._conversation_directory = ConversationDirectoryService(
            self.conversations, self._memory_admin
        )
        self._compose_chat()
        self._search_runtime = lambda: self.chat_runtime  # type: ignore[assignment, return-value]  # a FakeRuntime stands in for the SDK

    async def create_chat_session(  # noqa: PLR0913 - mirrors the application facade
        self,
        *,
        tenant_id: str,
        principal_id: str,
        user_id: str | None = None,
        title: str | None = None,
        project_id: str | None = None,
    ) -> AppResponse:
        """Create through the production path and remember the owner key it was created under."""
        created = await super().create_chat_session(
            tenant_id=tenant_id,
            principal_id=principal_id,
            user_id=user_id,
            title=title,
            project_id=project_id,
        )
        self.conversation_sessions.add(
            (tenant_id, principal_id, user_id or DEFAULT_USER, str(created.data["session_id"]))
        )
        return created

    def use_runtime(self, runtime: FakeRuntime) -> None:
        """Answer chat and search through ``runtime``, such as the canary search world's."""
        self.chat_runtime = runtime

    @property
    def runtime_settings(self) -> RuntimeSettings:
        """The settings of the test's environment, as composition would read them."""
        return RuntimeSettings()

    def health(self) -> AppResponse:
        """Report a ready development runtime."""
        return AppResponse(
            ok=True,
            data={
                "diagnostics": {
                    "mode": "development",
                    "runtime": {"provider": "app_test_double", "ready": True},
                }
            },
        )

    async def retrieve(  # noqa: PLR0913 - mirrors the application facade
        self,
        query: str,
        *,
        tenant_id: str | None = None,
        principal_id: str = "harborrag-cli",
        top_k: int = 10,
        filters: Mapping[str, object] | None = None,
        lane: RetrievalLane = RetrievalLane.HYBRID,
        mode: RetrievalMode = RetrievalMode.FLAT,
        observe_graph: bool = False,
        include_content: bool = False,
        include_metadata: bool = False,
        score_threshold: float = 0.0,
    ) -> AppResponse:
        """Record the search and answer the scripted passages it asks for."""
        self.retrieval_calls.append(
            {
                "query": query,
                "tenant_id": tenant_id,
                "principal_id": principal_id,
                "top_k": top_k,
                "filters": dict(filters or {}),
                "lane": lane,
                "mode": mode,
                "observe_graph": observe_graph,
                "include_content": include_content,
                "include_metadata": include_metadata,
                "score_threshold": score_threshold,
            }
        )
        return AppResponse(
            ok=True,
            data=retrieval_payload(
                lane=lane,
                top_k=top_k,
                include_content=include_content,
                include_metadata=include_metadata,
                score_threshold=score_threshold,
            ),
        )
