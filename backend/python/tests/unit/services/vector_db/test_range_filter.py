"""A closed-open range on an integer payload field (memory's said time, MEM-V2 V1.4): built once, read alike by every store.
The real stores run it in ``tests/integration/vector_db/test_memory_index_real_stores.py`` (``MemorySearchContract``)."""

from __future__ import annotations

import pytest

from app.modules.memory_index.index import SaidRange
from app.modules.memory_index.search import rrf
from app.services.vector_db.filters import build_filter_expression
from app.services.vector_db.models import FieldCondition, FilterExpression
from app.services.vector_db.opensearch.utils import OpenSearchUtils
from app.services.vector_db.pgvector.errors import PgVectorUnsupportedError
from app.services.vector_db.pgvector.sql_filters import compile_filter
from app.services.vector_db.qdrant.utils import QdrantUtils
from app.services.vector_db.redis.utils import field_conditions_to_redis_query

SAID = "metadata.saidAt"


def _expr(**ranges: tuple[int | None, int | None]) -> FilterExpression:
    return build_filter_expression(
        "must", must={"metadata.orgId": "o1"}, ranges={k.replace("__", "."): v for k, v in ranges.items()},
        build_conditions=lambda d: [FieldCondition(key=k, value=v) for k, v in d.items()],
    )


def test_a_range_is_one_must_condition_with_its_two_ends() -> None:
    expr = _expr(metadata__saidAt=(10, 20))
    assert expr.must[-1] == FieldCondition(key=SAID, gte=10, lt=20)
    assert expr.should == [] and expr.must_not == []


@pytest.mark.parametrize("bounds", [(None, None), (20, 20), (30, 20), (1.5, None), ("1", None), (True, None)])
def test_a_range_without_integer_ends_or_with_no_room_is_refused(bounds: tuple) -> None:
    with pytest.raises(ValueError):
        _expr(metadata__saidAt=bounds)


def test_qdrant_reads_it_as_a_native_closed_open_range() -> None:
    cond = QdrantUtils._generic_to_qdrant(FieldCondition(key=SAID, gte=10, lt=20))
    assert cond.key == SAID and (cond.range.gte, cond.range.lt, cond.range.gt, cond.range.lte) == (10, 20, None, None)
    assert cond.match is None


def test_opensearch_reads_it_as_a_range_query_with_only_the_ends_named() -> None:
    assert OpenSearchUtils._field_condition_to_clause(FieldCondition(key=SAID, gte=10, lt=20)) == {"range": {SAID: {"gte": 10, "lt": 20}}}
    assert OpenSearchUtils._field_condition_to_clause(FieldCondition(key=SAID, lt=20)) == {"range": {SAID: {"lt": 20}}}


def test_redis_reads_it_as_a_numeric_range_with_an_exclusive_end() -> None:
    assert field_conditions_to_redis_query([FieldCondition(key=SAID, gte=10, lt=20)]) == "@metadata_saidAt:[10 (20]"
    assert field_conditions_to_redis_query([FieldCondition(key=SAID, gte=10)]) == "@metadata_saidAt:[10 +inf]"
    assert field_conditions_to_redis_query([FieldCondition(key=SAID, lt=20)]) == "@metadata_saidAt:[-inf (20]"


def test_pgvector_reads_it_as_bound_ends_on_the_said_at_column() -> None:
    compiled = compile_filter(FilterExpression(must=[FieldCondition(key=SAID, gte=10, lt=20)]), first_param=3)
    held = "CASE WHEN jsonb_typeof(px.payload #> $5::text[]) = 'number' THEN (px.payload #>> $5::text[])::numeric END"
    assert compiled.where == (
        "((p.said_at >= $3::bigint AND p.said_at < $4::bigint) OR (p.said_at IS NULL AND EXISTS (SELECT 1 FROM retrieval.point_text px "
        f"WHERE px.org_id = $1 AND px.point_sk = p.point_sk AND {held} >= $3::bigint AND {held} < $4::bigint)))"
    )
    assert compiled.params == [10, 20, ["metadata", "saidAt"]]
    assert not compiled.needs_text  # the payload is probed by primary key, for rows whose column is NULL only
    one_end = compile_filter(FilterExpression(must=[FieldCondition(key=SAID, lt=20)]), first_param=3)
    assert one_end.where.startswith("((p.said_at < $3::bigint) OR (p.said_at IS NULL AND ") and one_end.params == [20, ["metadata", "saidAt"]]


def test_pgvector_refuses_a_range_on_a_key_without_a_column_or_outside_must() -> None:
    with pytest.raises(PgVectorUnsupportedError):
        compile_filter(FilterExpression(must=[FieldCondition(key="metadata.other", gte=1)]), first_param=1)
    with pytest.raises(ValueError, match="MUST"):
        compile_filter(FilterExpression(must_not=[FieldCondition(key=SAID, gte=1)]), first_param=1)


def test_said_range_is_closed_open_and_refuses_an_empty_or_non_epoch_range() -> None:
    period = SaidRange(10, 20)
    assert [period.holds(t) for t in (9, 10, 19, 20)] == [False, True, True, False]
    assert SaidRange(end_ms=5).holds(0) and SaidRange(start_ms=5).holds(10**13)
    for bad in ((None, None), (20, 10), (10, 10), (-1, None), (1.0, None)):
        with pytest.raises(ValueError):
            SaidRange(*bad)  # type: ignore[arg-type]


def test_rrf_sums_ranks_over_legs_and_breaks_ties_by_id() -> None:
    assert rrf([["a", "b", "c"], ["b"]]) == ["b", "a", "c"]  # in two legs beats first in one
    assert rrf([["b"], ["a"]]) == ["a", "b"]
    assert rrf([]) == []
