from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager

import pytest

from harborrag_core.contracts.errors import HarborNoIndexedContentError, StorageNotFoundError
from harborrag_engine.retrieval.service.contracts import RetrievalStep
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.testing.retrieval_fakes import FakeVectorRepository, policy, resources

pytestmark = pytest.mark.unit


class _NoCollection(FakeVectorRepository):
    async def search(self, query: object, *, context: object) -> list[object]:
        del query, context
        raise StorageNotFoundError("collection missing")

    hybrid_search = search
    sparse_search = search


class _StepRecorder:
    def __init__(self) -> None:
        self.failed: dict[RetrievalStep, bool] = {}

    def record_stale_candidate_rejections(self, count: int) -> None:
        del count

    def retrieval_step(self, step: RetrievalStep) -> AbstractContextManager[object]:
        return self._step(step)

    @contextmanager
    def _step(self, step: RetrievalStep) -> Iterator[None]:
        try:
            yield
        except Exception:
            self.failed[step] = True
            raise
        self.failed[step] = False


@pytest.mark.asyncio
async def test_a_tenant_with_no_index_is_told_so_without_a_failed_vector_query_step() -> None:
    telemetry = _StepRecorder()
    service = RuntimeRetrievalService(
        resources=resources(vectors=_NoCollection()), policy=policy(), telemetry=telemetry
    )

    with pytest.raises(HarborNoIndexedContentError):
        await service.retrieve("release notes", tenant_id="tenant-1")

    assert telemetry.failed[RetrievalStep.VECTOR_QUERY] is False
