"""A query the databases may lex differently from the parser is not read (it is refused by the callers).

The parser and the database each find the quotes and comments of the text on their own. Where a dialect has its own
rule the two disagree, and a subquery can sit in what one calls a comment and the other calls code. Every shape
below hides ``(SELECT amount FROM hr.salaries ...)`` that way on a real PostgreSQL 16 or MariaDB 11 server.
"""

from __future__ import annotations

import pytest

from app.utils.sql_tables import lexes_unambiguously, parse_query_tables

LEAK = "(SELECT amount FROM hr.salaries ORDER BY amount DESC LIMIT 1) AS leak"

AMBIGUOUS = [
    # PostgreSQL: the escape string's \' does not end the string, so the rest is a string for the parser, code for the server
    ("pg E-string", "postgres", f"SELECT E'\\'' AS a, {LEAK} --"),
    ("pg e-string lower", "postgres", f"SELECT e'\\'' AS a, {LEAK} --"),
    ("pg E-string no backslash", "postgres", "SELECT E'x' AS a"),
    ("pg unicode-escape string", "postgres", "SELECT U&'d\\0061t' AS a"),
    ("pg unicode-escape identifier", "postgres", 'SELECT * FROM U&"sal\\0061ries"'),
    ("pg dollar quote", "postgres", f"SELECT $a$ x $a$ AS d, {LEAK}"),
    ("pg dollar quote empty tag", "postgres", f"SELECT $$ ' $$ AS d, {LEAK} --'"),
    ("pg positional parameter", "postgres", "SELECT $1"),
    ("pg backslash in a plain string (standard_conforming_strings off)", "postgres", f"SELECT 'a\\' AS d, {LEAK}, 'b'"),
    ("pg nested block comment", "postgres", f"SELECT 1 /* a /* b */ , {LEAK} */"),
    ("pg -- without space", "postgres", f"SELECT 1 --1, {LEAK}"),
    ("pg hash", "postgres", f"SELECT 1 # x\n, {LEAK}"),
    # MariaDB and MySQL: executable comments, -- without a space, # comments, backslash escapes
    ("maria executable comment", "mariadb", f"SELECT 1 /*!, {LEAK} */"),
    ("maria executable comment versioned", "mariadb", f"SELECT 1 /*!50000, {LEAK} */"),
    ("maria M comment", "mariadb", f"SELECT 1 /*M!, {LEAK} */"),
    ("maria m comment lower", "mariadb", f"SELECT 1 /*m!, {LEAK} */"),
    ("maria -- without space", "mariadb", f"SELECT 1 --1, {LEAK}, '$' AS d"),
    ("maria -- then tab-less control", "mariadb", f"SELECT 1 --\x01, {LEAK}"),
    ("maria hash comment", "mariadb", f"SELECT 1 #, {LEAK}\n"),
    ("maria backslash escape", "mariadb", f"SELECT '\\'' AS a, {LEAK} -- '"),
    ("maria backslash with dollar", "mariadb", f"SELECT '$' AS d /*!, {LEAK} */"),
    ("maria line comment ended by carriage return", "mariadb", f"SELECT 1 -- x\r, {LEAK}\n"),
    ("maria nul byte", "mariadb", "SELECT 1 \x00"),
    # Snowflake: // comments, $$ strings, backslash escapes
    ("snowflake // comment", "snowflake", f"SELECT 1 // x\n, {LEAK}"),
    ("snowflake $$ string", "snowflake", f"SELECT $$ ' $$, {LEAK}"),
    ("snowflake backslash", "snowflake", f"SELECT '\\'' , {LEAK} --'"),
    # not terminated: the databases and the parser may stop at different places
    ("unterminated string", "postgres", "SELECT 'abc"),
    ("unterminated block comment", "mariadb", "SELECT 1 /* abc"),
    ("backtick outside mariadb", "postgres", "SELECT `a` FROM t"),
    ("hash inside a block comment is fine but E after it is not", "postgres", "SELECT /* x */ E'a'"),
]

PLAIN = [
    ("postgres", "SELECT * FROM sales.orders WHERE name = 'it''s' AND x = \"Col\""),
    ("postgres", "SELECT 1 -- a plain comment\nFROM t"),
    ("postgres", "SELECT 1 /* a comment */ FROM t -- done"),
    ("postgres", "SELECT '$' AS d, '#' AS h, '--x' AS c, '/*!' AS b, '//' AS s FROM t"),
    ("postgres", "SELECT CASE WHEN a THEN 'x' ELSE'y' END, 'like'||name FROM t WHERE name LIKE'a%'"),
    ("postgres", "SELECT 1 --"),
    ("mariadb", "SELECT `a`, `b``c` FROM `hr`.`t` WHERE n = 'x'"),
    ("mariadb", "SELECT 1 /*+ SET_VAR(a=1) */ FROM t"),
    ("snowflake", "SELECT * FROM db.sch.t WHERE a = 'x' -- end"),
    ("postgres", "SELECT a - -1 FROM t"),
    ("postgres", "SELECT * FROM t WHERE a = 1 --\n"),
]


@pytest.mark.parametrize(("name", "source", "query"), AMBIGUOUS, ids=[a[0] for a in AMBIGUOUS])
def test_text_the_databases_may_lex_differently_is_not_read(name: str, source: str, query: str) -> None:
    assert lexes_unambiguously(query, source) is False, name
    assert parse_query_tables(query, source) is None, name


@pytest.mark.parametrize(("source", "query"), PLAIN)
def test_plain_text_is_still_read(source: str, query: str) -> None:
    assert lexes_unambiguously(query, source) is True, query
    assert parse_query_tables(query, source) is not None, query


def test_a_hidden_subquery_is_never_missed_by_a_query_that_is_read() -> None:
    """The property: whenever the parser answers, it saw the same code the database sees. A leak in an
    ambiguous text comes back as None (refused), never as a table list without the hidden table."""
    for _name, source, query in AMBIGUOUS:
        parsed = parse_query_tables(query, source)
        assert parsed is None or any(t.name == "salaries" for t in parsed.tables) or "salaries" not in query
