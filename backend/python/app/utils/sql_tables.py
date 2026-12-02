"""Which tables a SQL query reads.

``parse_query_tables`` parses a query with sqlglot and returns every real table it touches, whatever the
shape: joins, subqueries, ``UNION``, quoted and schema-qualified names, several statements. A name that
refers to a ``WITH`` query is not a table, but only where that ``WITH`` is in scope: a table is never
mistaken for a ``WITH`` query it cannot see (``WITH t AS (SELECT * FROM t)`` reads the real ``t``).

Anything it cannot resolve is ``None`` (a query that does not parse, a command that is not a query), and
functions that read tables or files by themselves are listed so a guard can refuse them.
"""

from __future__ import annotations

from app.utils.sql_table_guard import ParsedQuery, TableName

# The SQL tool's source types, and the sqlglot dialect each one is parsed with.
_DIALECTS = {"postgres": "postgres", "snowflake": "snowflake", "mariadb": "mysql"}

# Table functions that read nothing from the database.
_PLAIN_TABLE_FUNCTIONS = frozenset({
    "generate_series", "exploding_generate_series", "generate_subscripts", "unnest", "flatten", "generator",
})
# Functions that read tables, files or other servers from a string they are given.
_READING_FUNCTION_NAMES = frozenset({
    "dblink", "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file", "load_file", "result_scan",
    "get_ddl", "current_query",
})
_READING_FUNCTION_PREFIXES = (
    "query_to_", "table_to_", "schema_to_", "database_to_", "cursor_to_", "dblink_", "lo_", "system$", "pg_ls_",
)


def _name_of(part: object) -> str | None:
    from sqlglot import exp

    return part.name if isinstance(part, exp.Identifier) else None


def _is_reading_function(name: str) -> bool:
    lowered = name.lower()
    return lowered in _READING_FUNCTION_NAMES or lowered.startswith(_READING_FUNCTION_PREFIXES)


def _visible_ctes(table: object) -> set[str]:
    """The ``WITH`` query names a reference can see, from where it stands: outer ``WITH`` clauses (all their
    queries when the reference is in the body they belong to, only the earlier ones when it is inside one of
    them, and the query itself only for ``RECURSIVE``)."""
    from sqlglot import exp

    names: set[str] = set()
    node = table
    while getattr(node, "parent", None) is not None:
        parent = node.parent  # type: ignore[attr-defined]
        if isinstance(parent, exp.With):
            ctes = parent.expressions
            position = ctes.index(node) if node in ctes else len(ctes)
            upto = position + 1 if parent.args.get("recursive") else position
            names.update(c.alias_or_name.lower() for c in ctes[:upto])
        else:
            with_clause = parent.args.get("with") if hasattr(parent, "args") else None
            if isinstance(with_clause, exp.With) and node is not with_clause:
                names.update(c.alias_or_name.lower() for c in with_clause.expressions)
        node = parent
    return names


def parse_query_tables(query: str, source_type: str) -> ParsedQuery | None:
    """The tables and table-reading functions of ``query``, or ``None`` when it cannot be resolved."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import SqlglotError

    dialect = _DIALECTS.get(source_type)
    if dialect is None or not isinstance(query, str):
        return None
    try:
        statements = [s for s in sqlglot.parse(query, read=dialect) if s is not None]
    except (SqlglotError, RecursionError):
        return None
    if not statements:
        return None

    tables: list[TableName] = []
    functions: list[str] = []
    for tree in statements:
        # Only queries: a command, or a statement shape this does not read, cannot be checked.
        if not isinstance(tree, exp.Query) or tree.find(exp.Command) is not None:
            return None
        for table in tree.find_all(exp.Table):
            this = table.this
            if not isinstance(this, exp.Identifier):
                function = this.sql_name() if isinstance(this, exp.Func) else type(this).__name__
                if str(function).lower() not in _PLAIN_TABLE_FUNCTIONS:
                    functions.append(str(function))
                continue
            schema, catalog = table.args.get("db"), table.args.get("catalog")
            schema_name, catalog_name = _name_of(schema), _name_of(catalog)
            if (schema is not None and schema_name is None) or (catalog is not None and catalog_name is None):
                return None
            if schema is None and catalog is None and this.name.lower() in _visible_ctes(table):
                continue
            tables.append(TableName(name=this.name, schema=schema_name, catalog=catalog_name))
        for function in tree.find_all(exp.Func):
            name = function.name if isinstance(function, exp.Anonymous) else function.sql_name()
            if name and _is_reading_function(str(name)):
                functions.append(str(name))
    return ParsedQuery(tables=tuple(dict.fromkeys(tables)), functions=tuple(dict.fromkeys(functions)))
