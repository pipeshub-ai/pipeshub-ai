"""``kg.listing.as_sets``: only the ``= ANY`` and ``<> ALL`` tests of array parameters longer than SET_MIN are written as set tests; the rest of the statement is left as written."""
from __future__ import annotations

from app.services.graph_db.postgres.kg import listing as kgl


def test_only_the_tests_of_long_arrays_become_set_tests() -> None:
    sql = ("SELECT 1 FROM unnest($2::bigint[]) AS u(x) WHERE NOT a = ANY($2::bigint[]) AND b <> ALL($3::bigint[]) AND c.id = ANY($12::text[]) AND d = $1 "
           "AND e <> ALL($2::bigint[])")
    long = list(range(kgl.SET_MIN + 1))
    values = ["org", long, list(range(kgl.SET_MIN)), *([None] * 8), [str(i) for i in long]]
    assert kgl.as_sets(sql, values) == ("SELECT 1 FROM unnest($2::bigint[]) AS u(x) WHERE NOT a IN (SELECT unnest($2::bigint[])) AND b <> ALL($3::bigint[]) "
                                        "AND c.id IN (SELECT unnest($12::text[])) AND d = $1 AND e NOT IN (SELECT unnest($2::bigint[]))")


def test_a_statement_with_no_long_array_is_unchanged() -> None:
    sql = "SELECT 1 FROM t WHERE a = ANY($2::bigint[])"
    assert kgl.as_sets(sql, ["org", [1, 2, 3]]) is sql
