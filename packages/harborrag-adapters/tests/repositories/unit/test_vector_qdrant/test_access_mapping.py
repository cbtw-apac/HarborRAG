"""Access scopes translated into Qdrant filters, with the refusals that precede translation."""

from __future__ import annotations

from types import ModuleType

import pytest
from qdrant_client import models as real_models

from harborrag_adapters.repositories.vector.qdrant.access import access_filter
from harborrag_adapters.repositories.vector.qdrant.mapping import QdrantMapper
from harborrag_core.contracts.errors import HarborAccessFilterRequiredError
from harborrag_core.indexing import SystemIndexRead, VectorAccess
from harborrag_core.ingestion.labels import LABEL_PROJECT_KEY, LABEL_SOURCE_KEY, LABEL_TENANT_KEY
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId
from harborrag_core.schemas.vector import FilterOperator, VectorFilter, VectorFilterCondition
from harborrag_core.security.context import AccessScope, ScopeCoverage

from .fakes import FakeModels

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = TenantId("CANARY-TENANT-A")
OTHER_TENANT = TenantId("CANARY-TENANT-B")
INDEX = "evidence"
USER_FILTER = VectorFilter(
    must=[VectorFilterCondition(field="kind", operator=FilterOperator.EQUALS, value="note")],
    should=[VectorFilterCondition(field="lang", operator=FilterOperator.EQUALS, value="en")],
)

all_models = pytest.mark.parametrize(
    "models",
    [FakeModels, real_models],
    ids=["fake_models", "qdrant_models"],
)


def _filter(
    models: ModuleType,
    *,
    must: list[object] | None = None,
    should: list[object] | None = None,
    must_not: list[object] | None = None,
) -> object:
    return models.Filter(must=must, should=should, must_not=must_not)  # type: ignore[attr-defined]  # models stands for the SDK module


def _equals(models: ModuleType, key: str, value: str) -> object:
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))  # type: ignore[attr-defined]  # models stands for the SDK module


def _any_of(models: ModuleType, key: str, values: list[str]) -> object:
    return models.FieldCondition(key=key, match=models.MatchAny(any=values))  # type: ignore[attr-defined]  # models stands for the SDK module


def _partial(
    projects: tuple[str, ...] = (),
    sources: tuple[str, ...] = (),
) -> AccessScope:
    return AccessScope(
        tenant_id=TENANT,
        coverage=ScopeCoverage.PARTIAL,
        project_ids=frozenset(ProjectId(item) for item in projects),
        source_ids=frozenset(SourceId(item) for item in sources),
    )


def _access(scope: VectorAccess, user_filter: VectorFilter | None, models: ModuleType) -> object:
    return access_filter(scope, user_filter, index_name=INDEX, tenant_id=TENANT, models=models)


def test_label_keys_are_the_core_label_constants() -> None:
    """Pins the payload keys, so a renamed key cannot stop matching what ingestion stamps.

    Mutant killed: Jira's ``project_id`` payload key used in place of ``harbor_project_id``.
    """
    assert (LABEL_TENANT_KEY, LABEL_PROJECT_KEY, LABEL_SOURCE_KEY) == (
        "harbor_tenant_id",
        "harbor_project_id",
        "harbor_source_id",
    )


@all_models
def test_tenant_scope_is_one_tenant_condition(models: ModuleType) -> None:
    """Kills a tenant scope that also adds project or source arms, or drops the tenant match."""
    result = _access(AccessScope.whole_tenant(TENANT), None, models)
    assert result == _filter(models, must=[_equals(models, LABEL_TENANT_KEY, TENANT)])


@all_models
def test_partial_scope_nests_its_arms_under_must(models: ModuleType) -> None:
    """Kills arms in the outer ``should``, where a user's ``should`` would merge and widen it."""
    result = _access(
        _partial(projects=("EMPLOYEES", "RECRUITING"), sources=("S2", "S1")), None, models
    )
    arms = _filter(
        models,
        should=[
            _any_of(models, LABEL_PROJECT_KEY, ["EMPLOYEES", "RECRUITING"]),
            _any_of(models, LABEL_SOURCE_KEY, ["S1", "S2"]),
        ],
    )
    assert result == _filter(models, must=[_equals(models, LABEL_TENANT_KEY, TENANT), arms])
    assert result.should is None  # type: ignore[attr-defined]  # result is an SDK filter


@all_models
@pytest.mark.parametrize(
    ("projects", "sources", "arm"),
    [
        (("EMPLOYEES",), (), (LABEL_PROJECT_KEY, ["EMPLOYEES"])),
        ((), ("S1",), (LABEL_SOURCE_KEY, ["S1"])),
    ],
    ids=["projects_only", "sources_only"],
)
def test_partial_scope_builds_only_non_empty_arms(
    models: ModuleType,
    projects: tuple[str, ...],
    sources: tuple[str, ...],
    arm: tuple[str, list[str]],
) -> None:
    """Kills the ``[...] or None`` trap, an empty arm turned into ``MatchAny(any=[])``."""
    result = _access(_partial(projects=projects, sources=sources), None, models)
    arms = _filter(models, should=[_any_of(models, *arm)])
    assert result == _filter(models, must=[_equals(models, LABEL_TENANT_KEY, TENANT), arms])


@all_models
def test_user_filter_with_should_stays_a_nested_filter(models: ModuleType) -> None:
    """Kills user conditions flattened into the outer filter or into the access arms."""
    result = _access(_partial(projects=("EMPLOYEES",)), USER_FILTER, models)
    arms = _filter(models, should=[_any_of(models, LABEL_PROJECT_KEY, ["EMPLOYEES"])])
    user = _filter(
        models,
        must=[_equals(models, "kind", "note")],
        should=[_equals(models, "lang", "en")],
    )
    assert result == _filter(models, must=[_equals(models, LABEL_TENANT_KEY, TENANT), arms, user])


@pytest.mark.parametrize(
    ("access", "index_name"),
    [
        (None, INDEX),
        (AccessScope.nothing(TENANT), INDEX),
        (AccessScope.whole_tenant(OTHER_TENANT), INDEX),
        (SystemIndexRead("memories"), INDEX),
    ],
    ids=["none", "nothing", "other_tenant", "system_read_other_index"],
)
def test_access_refused_before_translation(access: object, index_name: str) -> None:
    """Kills ``None`` returning ``cls.filter(user_filter)``, an unscoped search."""
    with pytest.raises(HarborAccessFilterRequiredError):
        access_filter(
            access,  # type: ignore[arg-type]  # the refusal cases are the wrong types on purpose
            USER_FILTER,
            index_name=index_name,
            tenant_id=TENANT,
            models=None,  # type: ignore[arg-type]  # a refusal must not reach the models
        )


@all_models
def test_system_read_keeps_only_the_user_filter(models: ModuleType) -> None:
    """Kills a system read that adds a tenant condition, which memories points do not carry."""
    result = access_filter(
        SystemIndexRead("memories"),
        USER_FILTER,
        index_name="memories",
        tenant_id=TENANT,
        models=models,
    )
    assert result == QdrantMapper.filter(USER_FILTER, models)
    assert (
        access_filter(
            SystemIndexRead("memories"),
            None,
            index_name="memories",
            tenant_id=TENANT,
            models=models,
        )
        is None
    )
