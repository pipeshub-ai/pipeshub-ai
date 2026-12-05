"""A name refers to a ``WITH`` query only when the database would read it as that name: quoting and case decide."""

from __future__ import annotations

import pytest

from app.utils.sql_tables import parse_query_tables


def _tables(query: str, source: str) -> set[str]:
    parsed = parse_query_tables(query, source)
    assert parsed is not None
    return {t.name for t in parsed.tables}


@pytest.mark.parametrize(
    ("query", "source", "reads"),
    [
        # PostgreSQL keeps the case of a quoted name and folds an unquoted one to lower case.
        ('WITH "SALARIES" AS (SELECT 1) SELECT * FROM salaries', "postgres", {"salaries"}),
        ('WITH salaries AS (SELECT 1) SELECT * FROM "SALARIES"', "postgres", {"SALARIES"}),
        ("WITH SALARIES AS (SELECT 1) SELECT * FROM salaries", "postgres", set()),
        ('WITH "salaries" AS (SELECT 1) SELECT * FROM SALARIES', "postgres", set()),
        ('WITH "S" AS (SELECT 1) SELECT * FROM "S"', "postgres", set()),
        # The database folds only ASCII letters here: the Kelvin sign (U+212A) is not a K, so it never shadows bank.
        ("WITH ban\u212a AS (SELECT 1) SELECT * FROM bank", "postgres", {"bank"}),
        ("WITH bank AS (SELECT 1) SELECT * FROM ban\u212a", "postgres", {"ban\u212a"}),
        ("WITH ban\u212a AS (SELECT 1) SELECT * FROM bank", "snowflake", {"bank"}),
        # Snowflake folds an unquoted name to upper case.
        ('WITH "salaries" AS (SELECT 1) SELECT * FROM salaries', "snowflake", {"salaries"}),
        ("WITH salaries AS (SELECT 1) SELECT * FROM SALARIES", "snowflake", set()),
        # MariaDB table names can be case sensitive, so a name matches only itself.
        ("WITH Salaries AS (SELECT 1) SELECT * FROM salaries", "mariadb", {"salaries"}),
        ("WITH salaries AS (SELECT 1) SELECT * FROM salaries", "mariadb", set()),
    ],
)
def test_a_with_query_shadows_a_table_only_by_the_databases_own_name_rules(query: str, source: str, reads: set[str]) -> None:
    assert _tables(query, source) == reads
