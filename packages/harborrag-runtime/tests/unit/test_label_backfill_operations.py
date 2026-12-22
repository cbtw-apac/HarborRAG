"""The label backfill composes Qdrant and FalkorDB, provisions first and closes every store."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from harborrag_adapters.repositories import HarborStorageValidationError
from harborrag_adapters.repositories.errors import StorageErrorContext
from harborrag_core.contracts.errors import (
    HarborCapabilityError,
    HarborConfigurationError,
    HarborNotFoundError,
)
from harborrag_core.ports.labels import LabelSummary
from harborrag_core.storage import StorageFamily
from harborrag_engine.ingestion.maintenance import (
    BackfillMode,
    LabelBackfillRequest,
)
from harborrag_runtime.ingestion.maintenance import label_backfill_operations as operations

pytestmark = [pytest.mark.unit, pytest.mark.acl, pytest.mark.asyncio]

TENANT = "tenant-a"
UNKNOWN_TENANT = "tenant-typo"


class _Store:
    """Records how a composed store is used."""

    def __init__(self, calls: list[str], name: str) -> None:
        self._calls = calls
        self._name = name

    def _log(self, method: str) -> None:
        self._calls.append(f"{self._name}.{method}")

    async def connect(self) -> None:
        self._log("connect")

    async def close(self) -> None:
        self._log("close")


class _Control(_Store):
    def __init__(self, calls: list[str], *, fail: bool = False) -> None:
        super().__init__(calls, "control")
        self.label_reader = self
        self.fail = fail

    async def tenant_exists(self, tenant_id: str) -> bool:
        self._log("tenant_exists")
        return tenant_id == TENANT

    async def summary(self, tenant_id: str, *, source_ids: object = ()) -> LabelSummary:
        self._log("summary")
        if self.fail:
            raise RuntimeError("store failed")
        return LabelSummary(tenant_id=tenant_id, sources=(), unmapped=())

    async def fill_missing(self, tenant_id: str, *, limit: int) -> int:
        return 0


class _Vectors(_Store):
    def __init__(self, calls: list[str]) -> None:
        super().__init__(calls, "vectors")
        self.specs: list[object] = []
        self.collection_exists = True

    async def index_exists(self, name: str, *, context: object) -> bool:
        self._log("index_exists")
        return self.collection_exists

    async def ensure_index(self, spec: object, *, context: object) -> None:
        self._log("ensure_index")
        self.specs.append(spec)

    async def count_records(self, *_args: object, **_kwargs: object) -> int:
        self._log("count_records")
        return 0


class _Graph(_Store):
    def __init__(self, calls: list[str]) -> None:
        super().__init__(calls, "graph")

    async def count_unlabelled(self, **_kwargs: object) -> int:
        return 0

    async def count_tenant_records_mislabelled(self, **_kwargs: object) -> int:
        return 0


def _settings(**overrides: object) -> SimpleNamespace:
    values = {"vector_provider": "qdrant", "graph_provider": "falkordb", "embedding_dimensions": 8}
    return SimpleNamespace(**{**values, **overrides})


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replace the builders with recording stubs; ``calls`` is their shared log."""
    calls: list[str] = []
    built = SimpleNamespace(
        calls=calls, control=_Control(calls), vectors=_Vectors(calls), graph=_Graph(calls)
    )
    monkeypatch.setattr(operations, "build_ingestion_control", lambda _settings: built.control)
    monkeypatch.setattr(operations, "build_vector_repository", lambda _settings: built.vectors)
    monkeypatch.setattr(operations, "build_knowledge_graph", lambda _settings: built.graph)
    return built


@pytest.mark.parametrize(
    "overrides",
    [{"vector_provider": "chroma"}, {"graph_provider": "neo4j"}],
)
async def test_backfill_refuses_other_vector_or_graph_providers(
    stores: SimpleNamespace, overrides: dict[str, str]
) -> None:
    """No store is built for a provider that cannot be labelled in place."""
    request = LabelBackfillRequest(TENANT, BackfillMode.VERIFY)

    with pytest.raises(HarborCapabilityError):
        await operations.run_label_backfill(_settings(**overrides), request)

    assert stores.calls == []


@pytest.mark.parametrize("mode", list(BackfillMode))
async def test_backfill_refuses_an_unknown_tenant_before_it_provisions_or_reads(
    stores: SimpleNamespace, mode: BackfillMode
) -> None:
    """A tenant with no ``tenants`` row is not found, and no store is provisioned or read.

    Mutant killed: "unknown tenant passes verify". Without the check a mistyped
    ``--tenant``, or the ``DEFAULT`` fallback, gets an evidence collection created for it
    and a VERIFY with no sources and no gaps, which passes.
    """
    with pytest.raises(HarborNotFoundError) as refused:
        await operations.run_label_backfill(_settings(), LabelBackfillRequest(UNKNOWN_TENANT, mode))

    assert str(refused.value) == f"tenant {UNKNOWN_TENANT} not found"
    worked = [call for call in stores.calls if not call.endswith(("connect", "close"))]
    assert worked == ["control.tenant_exists"]
    assert {"control.close", "vectors.close", "graph.close"} <= set(stores.calls)


@pytest.mark.parametrize("mode", [BackfillMode.APPLY, BackfillMode.VERIFY])
async def test_backfill_provisions_label_indexes_before_the_first_count(
    stores: SimpleNamespace, mode: BackfillMode
) -> None:
    """With the collection in place, provisioning runs after the tenant check, before counts.

    Mutant killed: dropping the provision step, or running it after the first count, so an
    existing collection is counted before it gains the label indexes.
    """
    await operations.run_label_backfill(_settings(), LabelBackfillRequest(TENANT, mode))

    calls = stores.calls
    assert calls.index("control.tenant_exists") < calls.index("vectors.ensure_index")
    assert calls.index("vectors.ensure_index") < calls.index("vectors.count_records")
    assert stores.vectors.specs[0].tenant_index == "harbor_tenant_id"


@pytest.mark.parametrize("mode", list(BackfillMode))
async def test_no_mode_creates_a_missing_evidence_collection(
    stores: SimpleNamespace, mode: BackfillMode
) -> None:
    """For a known tenant with no collection, nothing is provisioned.

    Mutant killed: "apply creates a collection". The new, empty one hides that the tenant's
    points were lost: the run then reports ``0/N`` points, and no later run says that the
    sources must be ingested again.
    """
    stores.vectors.collection_exists = False

    await operations.run_label_backfill(_settings(), LabelBackfillRequest(TENANT, mode))

    assert "vectors.ensure_index" not in stores.calls


@pytest.mark.parametrize("mode", [BackfillMode.APPLY, BackfillMode.VERIFY])
async def test_embedding_settings_of_another_dimension_are_a_configuration_error(
    stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, mode: BackfillMode
) -> None:
    """Mutant killed: the store's error passed on, which the CLI prints as an internal error."""

    async def refuse(spec: object, *, context: object) -> None:
        raise HarborStorageValidationError(
            "index already exists with another vector schema",
            context=StorageErrorContext(
                family=StorageFamily.VECTOR,
                backend="qdrant",
                instance_name="vectors",
                operation="ensure_index",
                metadata={"existing_dimension": 1024, "configured_dimension": 8},
            ),
        )

    monkeypatch.setattr(stores.vectors, "ensure_index", refuse)

    with pytest.raises(
        HarborConfigurationError, match="has 1024 dimensions.*give 8.*HARBORRAG_EMBEDDING_"
    ):
        await operations.run_label_backfill(_settings(), LabelBackfillRequest(TENANT, mode))


async def test_backfill_closes_every_store_when_the_run_fails(stores: SimpleNamespace) -> None:
    """A failing run still closes the control database, vectors and graph.

    Mutant killed: closing the stores outside ``finally``, which leaks connections on failure.
    """
    stores.control.fail = True

    with pytest.raises(RuntimeError, match="store failed"):
        await operations.run_label_backfill(
            _settings(), LabelBackfillRequest(TENANT, BackfillMode.VERIFY)
        )

    assert {"control.close", "vectors.close", "graph.close"} <= set(stores.calls)
