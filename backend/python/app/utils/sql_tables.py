"""Which tables a SQL query reads.

``parse_query_tables`` parses a query with sqlglot and returns every real table it touches, whatever the
shape: joins, subqueries, ``UNION``, quoted and schema-qualified names, several statements. A name that
refers to a ``WITH`` query is not a table, but only where that ``WITH`` is in scope: a table is never
mistaken for a ``WITH`` query it cannot see (``WITH t AS (SELECT * FROM t)`` reads the real ``t``).

Anything it cannot resolve is ``None`` (a query that does not parse, a command that is not a query). Anything
that could read a relation the table list does not show is listed in ``functions`` so a guard can refuse the
query: every function that is not on an allow-list of plain scalar and aggregate functions, a table function that
is not plain, ``TABLE(...)``, and any table of a system schema (``information_schema``, ``pg_catalog``...).
"""

from __future__ import annotations

from app.utils.sql_table_guard import ParsedQuery, TableName

# The SQL tool's source types, and the sqlglot dialect each one is parsed with.
_DIALECTS = {"postgres": "postgres", "snowflake": "snowflake", "mariadb": "mysql"}

# ----- what a query may call -------------------------------------------------------------------------------------
#
# The check is an allow-list. A function is allowed only when it is one of sqlglot's typed function nodes below,
# or an unqualified name from ``_PLAIN_FUNCTION_NAMES`` that sqlglot has no node for: all of them compute a value
# from their arguments and read no other relation. Everything else is refused, whatever its name: a function
# sqlglot does not know (``Anonymous``: ``ts_stat``, ``ts_rewrite``, ``query_to_xml``, ``dblink``,
# ``pg_read_file``, ``lo_import``, a user-defined function...), a qualified call (``public.lower(x)`` may be a
# user's function, not the built-in), a table function that is not listed, and ``TABLE(...)`` in Snowflake.
# Several functions run the query they are given as a string; a deny-list of them cannot be complete, so none is
# trusted until it is named here.
_ALLOWED_FUNCTION_NODES = (
    # aggregates and windows
    "Count", "Sum", "Avg", "Min", "Max", "Stddev", "StddevPop", "StddevSamp", "Variance", "VariancePop",
    "ArrayAgg", "GroupConcat", "LogicalAnd", "LogicalOr", "PercentileCont", "PercentileDisc", "RowNumber", "Rank",
    "DenseRank", "Ntile", "Lag", "Lead", "FirstValue", "LastValue", "NthValue",
    # conditionals and casts
    "Case", "If", "Coalesce", "Nullif", "Nvl2", "Greatest", "Least", "Cast", "TryCast", "Exists",
    # text
    "Lower", "Upper", "Length", "Trim", "Substring", "Concat", "ConcatWs", "Replace", "Left", "Right", "Initcap",
    "Pad", "Reverse", "Ascii", "Chr", "StrPosition", "SplitPart", "RegexpLike", "RegexpReplace", "MD5", "ToChar",
    "ToNumber",
    # numbers
    "Abs", "Ceil", "Floor", "Round", "Sqrt", "Exp", "Ln", "Log", "Pow", "Sign", "Pi", "Rand",
    # dates and times
    "CurrentDate", "CurrentTime", "CurrentTimestamp", "CurrentDatetime", "Extract", "DateAdd", "DateSub", "DateDiff",
    "DateTrunc", "TimestampTrunc", "TsOrDsAdd", "TsOrDsDiff", "TsOrDsToDate", "TimeToStr", "StrToTime", "StrToDate",
    "UnixToTime", "Year", "Month", "Day", "Week", "Quarter", "DayOfWeek", "DayOfMonth", "DayOfYear",
    # arrays, structs and JSON values
    "Array", "ArraySize", "Struct", "ParseJSON", "JSONExtract", "JSONExtractScalar", "JSONBExtract",
    "JSONBExtractScalar",
    # row sources that generate rows from their arguments
    "Unnest", "Explode", "ExplodingGenerateSeries", "GenerateSeries",
)
# Table functions that read nothing from the database: the only ones allowed in ``FROM`` (and in Snowflake's ``TABLE()``).
_PLAIN_TABLE_FUNCTION_NODES = ("Unnest", "Explode", "ExplodingGenerateSeries", "GenerateSeries")
# Scalar functions sqlglot has no node for (it reads them as ``Anonymous``), called without a schema.
_PLAIN_FUNCTION_NAMES = frozenset({
    "now", "age", "trunc", "clock_timestamp", "make_date", "make_timestamp", "btrim", "mode", "unix_timestamp", "row",
    "jsonb_array_length", "jsonb_extract_path_text", "json_extract_path_text", "to_json", "to_jsonb", "json_agg",
    "jsonb_agg", "json_build_object", "jsonb_build_object", "json_build_array", "jsonb_build_array", "try_to_number",
    "to_timestamp_ntz",
})
# Schemas and databases that describe the server and other people's queries and data. Never reachable when a
# connector has limits, whatever the connector indexed.
_SYSTEM_SCHEMAS = frozenset({
    "information_schema", "pg_catalog", "pg_toast", "sys", "mysql", "performance_schema", "snowflake",
    "account_usage", "organization_usage", "reader_account_usage",
})


def _node_types(names: tuple[str, ...]) -> tuple[type, ...]:
    """The sqlglot classes named, leaving out a name this sqlglot does not have (fewer allowed: fail closed)."""
    from sqlglot import exp

    return tuple(c for c in (getattr(exp, n, None) for n in names) if isinstance(c, type))


def _function_label(node: object) -> str:
    from sqlglot import exp

    return str(node.name if isinstance(node, exp.Anonymous) else getattr(node, "sql_name", lambda: type(node).__name__)())


def _refused_function(node: object) -> str | None:
    """The name of ``node`` when it is a function the allow-list does not cover, else ``None``."""
    from sqlglot import exp

    parent = getattr(node, "parent", None)
    if isinstance(parent, exp.Dot) and parent.expression is node:
        return _function_label(node)  # a qualified call: the schema may hold its own function of that name
    if isinstance(node, exp.Anonymous):
        name = str(node.name or "")
        return None if name.lower() in _PLAIN_FUNCTION_NAMES and isinstance(node.this, str) else _function_label(node)
    if not isinstance(node, _node_types(_ALLOWED_FUNCTION_NODES)):
        return _function_label(node)
    if isinstance(node, exp.Cast):
        target = node.args.get("to")
        # A cast to a user-defined type or ``regclass`` and kin names an object in the catalog.
        kind = getattr(target, "this", None)
        if not isinstance(kind, exp.DataType.Type) or kind in (exp.DataType.Type.USERDEFINED, exp.DataType.Type.UNKNOWN):
            return "CAST"
    return None


def _name_of(part: object) -> str | None:
    from sqlglot import exp

    return part.name if isinstance(part, exp.Identifier) else None


def _identifier_key(identifier: object, source_type: str) -> str | None:
    """What a name means to the database: an unquoted name is folded the way the dialect folds it (lower case in
    PostgreSQL, upper case in Snowflake), a quoted name keeps its case. MariaDB table names may be case sensitive,
    so there a name matches only itself. ``None`` for anything that is not a plain identifier, and for an unquoted
    name with a non-ASCII letter (it then shadows nothing, and a reference to it is reported)."""
    from sqlglot import exp

    if not isinstance(identifier, exp.Identifier) or not isinstance(identifier.this, str):
        return None
    name = identifier.this
    if identifier.args.get("quoted") or source_type == "mariadb":
        return name
    if not name.isascii():
        return None  # the database folds only ASCII letters in a multibyte encoding: never treat it as the same name
    return name.upper() if source_type == "snowflake" else name.lower()


def _cte_keys(ctes: list, source_type: str) -> set[str]:
    keys = (_identifier_key(getattr(c.args.get("alias"), "this", None), source_type) for c in ctes)
    return {k for k in keys if k is not None}


def _visible_ctes(table: object, source_type: str) -> set[str]:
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
            names.update(_cte_keys(ctes[:upto], source_type))
        else:
            with_clause = parent.args.get("with") if hasattr(parent, "args") else None
            if isinstance(with_clause, exp.With) and node is not with_clause:
                names.update(_cte_keys(with_clause.expressions, source_type))
        node = parent
    return names


_LINE_COMMENT_OK = frozenset("\t")


def lexes_unambiguously(query: str, source_type: str) -> bool:
    """Whether every database this module parses for reads ``query`` with the same quotes and comments.

    The parser and the database lex the text on their own, and they differ where a dialect has its own rule: a
    backslash in a string, ``E'..'`` and ``U&'..'`` strings, dollar quotes, executable comments (``/*! */``,
    ``/*M! */``), ``--`` without a space, ``#`` comments, nested block comments, ``//`` comments. A subquery can sit
    in text one side reads as a comment or string and the other as code. So a query that uses any of these is not
    read at all: the text the parser saw is then the text the database runs, because both read it the plain way
    (``'..'`` and ``".."`` with doubled quotes, ``-- `` line comments, ``/* */`` comments that do not nest).
    A scan that is unsure answers ``False``.
    """
    backtick_ok = source_type == "mariadb"
    n = len(query)
    i = 0
    while i < n:
        c = query[i]
        if c == "\\" or c == "\x00" or c in "$#":
            return False
        if c == "'" or c == '"' or c == "`":
            if c == "`" and not backtick_ok:
                return False
            prev = query[i - 1] if i else ""
            before = query[i - 2] if i > 1 else ""
            if c != "`" and (
                (prev in ("e", "E") and not (before.isalnum() or before in "_$"))
                or (prev == "&" and before in ("u", "U"))
            ):
                return False  # an escape string or a Unicode-escape literal
            j = i + 1
            while True:
                j = query.find(c, j)
                if j < 0:
                    return False  # unterminated
                if query.startswith(c, j + 1):
                    j += 2
                    continue
                break
            if "\\" in query[i:j]:
                return False
            i = j + 1
            continue
        if c == "/" and query.startswith("//", i):
            return False
        if c == "/" and query.startswith("/*", i):
            if query.startswith(("/*!", "/*M!", "/*m!"), i):
                return False
            end = query.find("*/", i + 2)
            if end < 0 or "/*" in query[i + 2:end]:
                return False
            i = end + 2
            continue
        if c == "-" and query.startswith("--", i):
            nxt = query[i + 2] if i + 2 < n else ""
            if nxt and not nxt.isspace():
                return False
            end = query.find("\n", i)
            end = n if end < 0 else end
            if any(not (ch.isprintable() or ch in _LINE_COMMENT_OK) for ch in query[i:end]):
                return False
            i = end
            continue
        i += 1
    return True


def called_function_names(query: str, source_type: str) -> tuple[str, ...]:
    """The lower-case names of the unqualified function calls ``query`` makes that the allow-list accepts by name
    (``lower``, ``count``...), under every name the database may know each by. A database resolves such a call through
    its own search path, so a caller that must run only the built-in functions asks the database whether another
    function of that name is reachable.
    Empty when the query is not read (``parse_query_tables`` is ``None``)."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import SqlglotError

    dialect = _DIALECTS.get(source_type)
    if dialect is None or not isinstance(query, str) or not lexes_unambiguously(query, source_type):
        return ()
    try:
        statements = [s for s in sqlglot.parse(query, read=dialect) if s is not None]
    except (SqlglotError, RecursionError):
        return ()
    names: set[str] = set()
    for tree in statements:
        for f in tree.find_all(exp.Func):
            if _refused_function(f) is not None:
                continue
            if isinstance(f, exp.Anonymous):
                names.add(str(f.name).lower())
            else:
                # Every name the database may know the call by (``char_length`` is ``length``, ``ceiling`` is ``ceil``).
                names.update(n.lower() for n in type(f).sql_names())
                names.add(_function_label(f).lower())
    return tuple(sorted(names))


def parse_query_tables(query: str, source_type: str) -> ParsedQuery | None:
    """The tables and table-reading functions of ``query``, or ``None`` when it cannot be resolved (a text the
    databases and the parser could read differently counts as not resolved: see ``lexes_unambiguously``)."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import SqlglotError

    dialect = _DIALECTS.get(source_type)
    if dialect is None or not isinstance(query, str) or not lexes_unambiguously(query, source_type):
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
        table_functions = _node_types(_PLAIN_TABLE_FUNCTION_NODES)
        for table in tree.find_all(exp.Table):
            this = table.this
            if not isinstance(this, exp.Identifier):
                # A row source that is not a named table: only a plain table function (``generate_series``...).
                if not isinstance(this, table_functions):
                    functions.append(_function_label(this) if isinstance(this, exp.Func) else type(this).__name__)
                continue
            schema, catalog = table.args.get("db"), table.args.get("catalog")
            schema_name, catalog_name = _name_of(schema), _name_of(catalog)
            if (schema is not None and schema_name is None) or (catalog is not None and catalog_name is None):
                return None
            if any(n is not None and n.lower() in _SYSTEM_SCHEMAS for n in (schema_name, catalog_name)):
                functions.append(f"{catalog_name + '.' if catalog_name else ''}{schema_name or ''}.{this.name}")
            if schema is None and catalog is None and _identifier_key(this, source_type) in _visible_ctes(table, source_type):
                continue  # a name of a ``WITH`` query in scope, by the database's own rules for names
            tables.append(TableName(name=this.name, schema=schema_name, catalog=catalog_name))
        # Row sources that are not ``Table`` nodes: Snowflake's ``TABLE(...)`` reads its argument as a relation
        # (a table name, ``RESULT_SCAN``, ``INFORMATION_SCHEMA.QUERY_HISTORY()``), so only a plain table function
        # may sit inside it.
        functions.extend("TABLE" for source in tree.find_all(exp.TableFromRows) if not isinstance(source.this, table_functions))
        for function in tree.find_all(exp.Func):
            refused = _refused_function(function)
            if refused:
                functions.append(refused)
    return ParsedQuery(tables=tuple(dict.fromkeys(tables)), functions=tuple(dict.fromkeys(functions)))
