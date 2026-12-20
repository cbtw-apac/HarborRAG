"""A tenant with no evidence index is told so, and the vector step is not reported as failed."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager

import pytest

from harborrag_core.contracts.errors import HarborNoIndexedContentError, StorageNotFoundError
from harborrag_engine.retrieval.service.contracts import RetrievalStep
from harborrag_engine.retrieval.service.service import RuntimeRetrievalService
from harborrag_engine.security import DropReason
from harborrag_engine.testing.retrieval_fakes import (
    FakeVectorRepository,
    policy,
    reader_access,
    resources,
)

pytestmark = pytest.mark.unit


class _NoCollection(FakeVectorRepository):
    async def search(self, query: object, *, access: object, context: object) -> list[object]:
        del query, access, context
        raise StorageNotFoundError("collection missing")

    hybrid_search = search
    sparse_search = search


class _StepRecorder:
    def __init__(self) -> None:
        self.failed: dict[RetrievalStep, bool] = {}

    def record_final_check_drops(self, dropped: Mapping[DropReason, int]) -> None:
        del dropped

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
    """A missing collection raises no-indexed-content, and the vector step is not failed."""
    telemetry = _StepRecorder()
    service = RuntimeRetrievalService(
        resources=resources(vectors=_NoCollection()), policy=policy(), telemetry=telemetry
    )

    with pytest.raises(HarborNoIndexedContentError):
        await service.retrieve("release notes", tenant_id="tenant-1", access=reader_access())

    assert telemetry.failed[RetrievalStep.VECTOR_QUERY] is False
