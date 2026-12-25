from __future__ import annotations

import pytest

from harborrag_adapters.repositories.vector.qdrant.mapping import QdrantMapper
from harborrag_core.schemas.vector import (
    FilterOperator,
    VectorDistance,
    VectorFilter,
    VectorFilterCondition,
)

from .fakes import Condition, ExtendedModels, FakeModels

pytestmark = pytest.mark.unit


def test_distance_and_vector_distance_round_trip_all_metrics() -> None:
    for distance in VectorDistance:
        provider_value = QdrantMapper.distance(distance, FakeModels)
        assert QdrantMapper.vector_distance(provider_value, FakeModels) == distance


def test_point_id_is_stable_for_canonical_identity() -> None:
    first = QdrantMapper.point_id("chunk:1")
    second = QdrantMapper.point_id("chunk:1")
    changed = QdrantMapper.point_id("chunk:2")
    assert first == second
    assert first != changed


def test_filter_without_value_is_absent_inside_tenant_collection() -> None:
    assert QdrantMapper.filter(None, ExtendedModels) is None


def test_filter_combines_must_should_and_must_not() -> None:
    filter_value = VectorFilter(
        must=[VectorFilterCondition(field="a", operator=FilterOperator.EQUALS, value=1)],
        should=[VectorFilterCondition(field="b", operator=FilterOperator.EQUALS, value=2)],
        must_not=[VectorFilterCondition(field="c", operator=FilterOperator.EQUALS, value=3)],
    )

    result = QdrantMapper.filter(filter_value, ExtendedModels)

    assert len(result.must) == 1
    assert len(result.should) == 1
    assert len(result.must_not) == 1


def test_condition_covers_every_supported_filter_operator() -> None:
    equals = QdrantMapper.condition(
        Condition(field="a", operator=FilterOperator.EQUALS, value="x"), ExtendedModels
    )
    assert equals.match.value == "x"

    in_condition = QdrantMapper.condition(
        Condition(field="a", operator=FilterOperator.IN, value=[1, 2]), ExtendedModels
    )
    assert in_condition.match.any == [1, 2]

    exists_true = QdrantMapper.condition(
        Condition(field="a", operator=FilterOperator.EXISTS, value=True),
        ExtendedModels,
    )
    assert exists_true.must_not[0].is_null.key == "a"

    exists_false = QdrantMapper.condition(
        Condition(field="a", operator=FilterOperator.EXISTS, value=False),
        ExtendedModels,
    )
    assert exists_false.is_null.key == "a"

    greater_than = QdrantMapper.condition(
        Condition(field="a", operator=FilterOperator.GREATER_THAN, value=5),
        ExtendedModels,
    )
    assert greater_than.range.gt == 5

    greater_or_equal = QdrantMapper.condition(
        Condition(field="a", operator=FilterOperator.GREATER_THAN_OR_EQUAL, value=5),
        ExtendedModels,
    )
    assert greater_or_equal.range.gte == 5

    less_than = QdrantMapper.condition(
        Condition(field="a", operator=FilterOperator.LESS_THAN, value=5),
        ExtendedModels,
    )
    assert less_than.range.lt == 5

    less_or_equal = QdrantMapper.condition(
        Condition(field="a", operator=FilterOperator.LESS_THAN_OR_EQUAL, value=5),
        ExtendedModels,
    )
    assert less_or_equal.range.lte == 5

    not_equals = QdrantMapper.condition(
        Condition(field="a", operator=FilterOperator.NOT_EQUALS, value="x"),
        ExtendedModels,
    )
    assert not_equals.must_not[0].match.value == "x"

    not_in = QdrantMapper.condition(
        Condition(field="a", operator=FilterOperator.NOT_IN, value=[1, 2]),
        ExtendedModels,
    )
    assert not_in.must_not[0].match.any == [1, 2]

    with pytest.raises(ValueError, match="unsupported Qdrant filter operator"):
        QdrantMapper.condition(Condition(field="a", operator="unsupported"), ExtendedModels)


@pytest.mark.parametrize("value", [5, 5.0, 3.5, -2, 0])
def test_equality_on_a_number_is_the_range_that_holds_only_that_number(value: float) -> None:
    """Qdrant matches exactly on whole numbers only, and source fields store decimals."""
    only_value = FakeModels.FieldCondition(
        key="fields.points", range=ExtendedModels.Range(gte=value, lte=value)
    )

    equals, not_equals = (
        QdrantMapper.condition(
            VectorFilterCondition(field="fields.points", operator=operator, value=value),
            ExtendedModels,
        )
        for operator in (FilterOperator.EQUALS, FilterOperator.NOT_EQUALS)
    )

    assert equals == only_value
    assert not_equals.must_not == [only_value]


@pytest.mark.parametrize("value", [True, False])
def test_equality_on_a_bool_is_an_exact_match(value: object) -> None:
    """A bool is not read as the number 1 or 0, which no stored bool lies between."""
    condition = VectorFilterCondition(field="fields.remote", value=value)

    assert QdrantMapper.condition(condition, ExtendedModels).match.value is value


def test_normalize_score_covers_every_distance_branch() -> None:
    assert QdrantMapper.normalize_score(1.0, VectorDistance.COSINE) == 1.0
    assert QdrantMapper.normalize_score(-3.0, VectorDistance.COSINE) == 0.0
    assert 0.9 < QdrantMapper.normalize_score(5.0, VectorDistance.DOT_PRODUCT) < 1.0
    assert 0.0 < QdrantMapper.normalize_score(-5.0, VectorDistance.DOT_PRODUCT) < 0.1
    assert QdrantMapper.normalize_score(0.0, VectorDistance.EUCLIDEAN) == 1.0
    assert 0.0 < QdrantMapper.normalize_score(1.0, VectorDistance.MANHATTAN) < 1.0
