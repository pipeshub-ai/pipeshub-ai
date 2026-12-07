"""``kg.listing.one_row``: only the array parameters longer than ONE_ROW_MIN are read through a one-row subquery; the rest of the statement is left as written."""
from __future__ import annotations

from app.services.graph_db.postgres.kg import listing as kgl


def test_only_the_long_arrays_are_read_through_one_row() -> None:
    sql = "SELECT 1 FROM t WHERE a = ANY($2::bigint[]) AND b <> ALL($3::bigint[]) AND c = ANY($12::text[]) AND d = $1 AND e = ANY($2::bigint[])"
    long = list(range(kgl.ONE_ROW_MIN + 1))
    values = ["org", long, list(range(kgl.ONE_ROW_MIN)), *([None] * 8), [str(i) for i in long]]
    assert kgl.one_row(sql, values) == ("SELECT 1 FROM t WHERE a = ANY(((SELECT $2::bigint[])::bigint[])) AND b <> ALL($3::bigint[]) "
                                        "AND c = ANY(((SELECT $12::text[])::text[])) AND d = $1 AND e = ANY(((SELECT $2::bigint[])::bigint[]))")


def test_a_statement_with_no_long_array_is_unchanged() -> None:
    sql = "SELECT 1 FROM t WHERE a = ANY($2::bigint[])"
    assert kgl.one_row(sql, ["org", [1, 2, 3]]) is sql
