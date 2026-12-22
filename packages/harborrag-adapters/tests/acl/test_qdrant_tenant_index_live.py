"""A real Qdrant keeps the label indexes and finds the points whose labels are missing or differ."""

from __future__ import annotations

import secrets
import uuid

import pytest
from qdrant_client import AsyncQdrantClient

from harborrag_adapters.repositories.vector.qdrant import (
    QdrantVectorConfig,
    QdrantVectorRepository,
)
from harborrag_core.indexing import VectorIndexRecord
from harborrag_core.ingestion.labels import LABEL_PAYLOAD_KEYS, LABEL_TENANT_KEY, SourceLabels
from harborrag_core.schemas.ids import TenantId
from harborrag_core.schemas.storage import StorageOperationContext
from harborrag_core.schemas.vector import SparseVector
from harborrag_engine.ingestion import (
    EVIDENCE_INDEX,
    VectorProjectionPolicy,
    VectorProjectionStore,
)

pytestmark = [pytest.mark.integration, pytest.mark.acl]

TENANT = "CANARY-TENANT-A"
LABELS = SourceLabels(TENANT, "prj_live", "src_live")


@pytest.mark.asyncio
async def test_live_collection_reports_label_indexes_and_is_tenant(acl_qdrant_url: str) -> None:
    """Kills the mutant that creates the tenant label index without ``is_tenant``.

    The fake client in the unit suite cannot tell whether a real Qdrant keeps the flag.
    """
    namespace = f"acl_{secrets.token_hex(6)}"
    repository = QdrantVectorRepository(
        QdrantVectorConfig(url=acl_qdrant_url, prefer_grpc=False, namespace_prefix=namespace)
    )
    context = StorageOperationContext.system(tenant_id=TENANT)
    spec = VectorProjectionPolicy(dimension=3).index(EVIDENCE_INDEX, tenant_id=TENANT)
    raw = AsyncQdrantClient(url=acl_qdrant_url, prefer_grpc=False)
    await repository.connect()
    try:
        await repository.ensure_index(spec, context=context)
        names = [
            item.name
            for item in (await raw.get_collections()).collections
            if namespace in item.name
        ]
        assert len(names) == 1
        schema = (await raw.get_collection(names[0])).payload_schema
        assert set(LABEL_PAYLOAD_KEYS) <= set(schema)
        assert schema[LABEL_TENANT_KEY].params.is_tenant is True
        for key in LABEL_PAYLOAD_KEYS:
            assert schema[key].data_type.value == "keyword"
    finally:
        for name in [
            item.name
            for item in (await raw.get_collections()).collections
            if namespace in item.name
        ]:
            await raw.delete_collection(name)
        await raw.close()
        await repository.close()


@pytest.mark.asyncio
async def test_live_label_check_finds_missing_and_differing_labels(acl_qdrant_url: str) -> None:
    """Kills the mutant that asks only for a label that differs, so an absent one passes.

    Whether a real Qdrant counts an absent payload key as not equal is its own rule, which
    the in-memory double of the unit suite cannot show.
    """
    namespace = f"acl_{secrets.token_hex(6)}"
    repository = QdrantVectorRepository(
        QdrantVectorConfig(url=acl_qdrant_url, prefer_grpc=False, namespace_prefix=namespace)
    )
    context = StorageOperationContext.system(tenant_id=TENANT)
    policy = VectorProjectionPolicy(dimension=3)
    store = VectorProjectionStore(repository, policy)
    payloads = {
        "labelled": LABELS.payload(),
        "absent": {},
        "other-source": {**LABELS.payload(), "harbor_source_id": "src_other"},
    }
    raw = AsyncQdrantClient(url=acl_qdrant_url, prefer_grpc=False)
    await repository.connect()
    try:
        await repository.ensure_index(
            policy.index(EVIDENCE_INDEX, tenant_id=TENANT), context=context
        )
        await repository.upsert_records(
            EVIDENCE_INDEX,
            [
                VectorIndexRecord(
                    id=str(uuid.uuid4()),
                    tenant_id=TenantId(TENANT),
                    vector=[0.1, 0.2, 0.3],
                    sparse_vector=SparseVector(indices=[1], values=[1.0]),
                    payload={"tenant_id": TENANT, "document_version_id": version, **labels},
                )
                for version, labels in payloads.items()
            ],
            context=context,
        )
        found = {
            version: await store.has_unlabelled_points(version, LABELS, context=context)
            for version in payloads
        }
        assert found == {"labelled": False, "absent": True, "other-source": True}
    finally:
        for item in (await raw.get_collections()).collections:
            if namespace in item.name:
                await raw.delete_collection(item.name)
        await raw.close()
        await repository.close()
