"""Names of tables as the database compares them, and what a limited query reads (no database needed)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.utils.sql_table_guard import TableName, fold_name
from app.utils.sql_tables import (
    parse_query_tables,
    query_relations,
    unqualified_table_spans,
)

KELVIN = "\N{KELVIN SIGN}"


@pytest.mark.parametrize(
    ("name", "quoted", "source", "expected"),
    [
        ("ORDERS", False, "postgres", "orders"),
        ("ORDERS", True, "postgres", "ORDERS"),
        ("Orders", False, "postgres", "orders"),
        (f"{KELVIN}pi", False, "postgres", None),  # the database folds ASCII only: not the same name as ``kpi``
        (f"{KELVIN}pi", True, "postgres", f"{KELVIN}pi"),
        ("orders", False, "snowflake", "ORDERS"),
        ("orders", True, "snowflake", "orders"),
        ("ORDERS", False, "mariadb", "ORDERS"),
        ("orders", True, "mariadb", "orders"),
    ],
)
def test_a_name_is_folded_the_way_the_database_folds_it(name: str, quoted: bool, source: str, expected: str | None) -> None:
    assert fold_name(name, quoted=quoted, source_type=source) == expected


def test_a_table_name_resolves_each_part_on_its_own() -> None:
    ref = TableName(name="Orders", schema="Public", catalog="Db", schema_quoted=True)
    assert ref.resolved("postgres") == ("orders", "Public", "db")
    assert TableName(name=f"{KELVIN}pi", schema="public").resolved("postgres") is None


@pytest.mark.parametrize(
    ("query", "source", "expected"),
    [
        ('SELECT * FROM public."ORDERS"', "postgres", (("public", "ORDERS"),)),
        ("SELECT * FROM Public.Orders", "postgres", (("public", "orders"),)),
        ('SELECT * FROM public."orders" a JOIN public.orders b ON a.n = b.n', "postgres", (("public", "orders"),)),
        ("SELECT * FROM ORDERS", "mariadb", ((None, "ORDERS"),)),
        ("SELECT * FROM `ORDERS`", "mariadb", ((None, "ORDERS"),)),
        ("SELECT * FROM app.orders", "mariadb", (("app", "orders"),)),
        ("SELECT * FROM orders", "snowflake", ((None, "ORDERS"),)),
        ('SELECT * FROM "orders"', "snowflake", ((None, "orders"),)),
        ("WITH t AS (SELECT 1 AS n) SELECT * FROM t", "postgres", ()),
        (f"SELECT * FROM public.{KELVIN}pi", "postgres", None),
        ("SELECT * FROM information_schema.tables", "postgres", None),
        ("SELECT * FROM public.orders; DELETE FROM public.orders", "postgres", None),
    ],
)
def test_the_relations_a_query_reads_are_named_as_the_database_compares_them(
    query: str, source: str, expected: tuple | None,
) -> None:
    assert query_relations(query, source) == expected


def test_a_quoted_name_differing_only_in_case_is_another_relation_than_the_unquoted_one() -> None:
    assert query_relations('SELECT 1 FROM public."ORDERS"', "postgres") != query_relations("SELECT 1 FROM public.orders", "postgres")


@pytest.mark.parametrize("query", ["SELECT date_add('x') AS d", "SELECT date_sub('x') AS d", "SELECT date_add('x', 1) AS d"])
def test_a_text_the_parser_does_not_expect_is_not_resolved_and_raises_nothing(query: str) -> None:
    parsed = parse_query_tables(query, "mariadb")
    assert parsed is None or parsed.functions  # refused, not an exception


def test_an_exception_of_the_parser_is_not_resolved_and_its_text_goes_nowhere() -> None:
    with patch("sqlglot.parse", side_effect=AttributeError("secret text of the parser")):
        assert parse_query_tables("SELECT 1", "mariadb") is None
        assert unqualified_table_spans("SELECT 1", "postgres") is None
        assert query_relations("SELECT 1", "mariadb") is None


@pytest.mark.parametrize("condition", [
    "a = 1 AND b = 2", "a = 1 OR b = 2", "a > 1 AND (b < 2 OR c)", "NOT a = 1", "a IN (1, 2) AND b BETWEEN 1 AND 2",
    "a IS NULL OR a LIKE 'x%'", "a || 'x' = 'y' AND a + 1 > 2",
])
@pytest.mark.parametrize("source", ["postgres", "mariadb", "snowflake"])
def test_plain_operators_and_boolean_connectives_are_not_functions(condition: str, source: str) -> None:
    parsed = parse_query_tables(f"SELECT a FROM s.t WHERE {condition}", source)
    assert parsed is not None and parsed.functions == ()


@pytest.mark.parametrize("query", [
    "SELECT m::text FROM s.t m", "SELECT row_to_json(t) FROM s.t", "SELECT (m).a FROM s.t AS m", "SELECT CAST(t AS text) FROM s.t",
    'SELECT "T"::text FROM s."T"',
])
def test_a_whole_row_reference_is_refused_because_a_cast_on_the_row_type_runs_the_owners_code(query: str) -> None:
    parsed = parse_query_tables(query, "postgres")
    assert parsed is not None and parsed.functions


@pytest.mark.parametrize("query", [
    "SELECT m.a, t2.b FROM s.t m JOIN s.u t2 ON m.id = t2.id", "SELECT a FROM s.t", "SELECT t.* FROM s.t", "SELECT count(*) FROM s.t m",
])
def test_a_column_or_a_qualified_name_is_not_a_whole_row_reference(query: str) -> None:
    parsed = parse_query_tables(query, "postgres")
    assert parsed is not None and parsed.functions == ()
