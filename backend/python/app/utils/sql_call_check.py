"""How the functions a query calls are kept to the database's own, for a connector that limits tables.

The table check allows plain functions by name. A database resolves a name that is not one of its built-ins to whatever
the connection's role can reach (a schema on the search path, the default database). So on a connector that limits
tables, the query runs only where its names resolve to the database's own objects. A connector with no limits runs
every query as before and never comes through here.

* PostgreSQL: the query runs with ``search_path`` set to ``pg_catalog`` (and the session's own temporary schema), in
  its own read-only transaction, so every unqualified function, operator, type and domain it names resolves from
  ``pg_catalog`` and from nothing a role can write to. The tables are written with their schema for that reason (the
  guard does it). A check in the same transaction also refuses a database that holds a cast whose function is outside
  ``pg_catalog`` (a cast calls its function under no name).
* MariaDB: a called name must be a MariaDB built-in written with the ``(`` right after it (with a space, the server
  reads a built-in's name as a stored function of the default database).
* Snowflake: a called name must be a standard SQL name. Snowflake's own rules for a user function of the same name as a
  system function are not relied on, so a non-standard name is refused.
"""

from __future__ import annotations

from app.utils.sql_tables import QueryCalls, called_names

__all__ = [
    "CALLS_REFUSED", "GENERIC_ERROR", "MARIADB_RELATION_CHECK", "MARIADB_TABLE_ENGINES", "OBJECTS_REFUSED",
    "POSTGRES_CAST_CHECK", "POSTGRES_RELATION_CHECK", "POSTGRES_SEARCH_PATH", "UNQUALIFIED_TABLES", "refused_calls",
    "safe_error_text",
]

CALLS_REFUSED = "The query was not run: it calls a function or operator that is not one of the database's own."
GENERIC_ERROR = "The query could not be run. Check the query and try again."

# The built-ins of MariaDB 11.4 that the allow-list can admit. ``_MARIADB_PROBED``: every name of a candidate list for which
# a call runs a native function (``SELECT name(...)`` does not fail with "function does not exist").
# ``_MARIADB_LISTED``: ``information_schema.SQL_FUNCTIONS`` plus the functions with their own syntax (``CAST(x AS t)``,
# ``EXTRACT(u FROM x)``...). ``tests/integration/sql_tables`` checks both against a real server.
_MARIADB_PROBED = frozenset({
    "abs", "acos", "add_months", "adddate", "ascii", "asin", "atan", "atan2", "avg", "bin", "bit_and",
    "bit_count", "bit_length", "bit_or", "bit_xor", "ceil", "ceiling", "char", "char_length",
    "character_length", "chr", "coalesce", "collation", "compress", "concat", "concat_ws", "contains", "conv",
    "convert_tz", "cos", "cot", "count", "cume_dist", "curdate", "current_date", "current_time",
    "current_timestamp", "current_user", "curtime", "database", "date", "date_format", "datediff", "day",
    "dayname", "dayofmonth", "dayofweek", "dayofyear", "decode", "degrees", "dense_rank", "elt", "encode",
    "exp", "export_set", "field", "find_in_set", "first_value", "floor", "format", "from_base64", "from_days",
    "from_unixtime", "greatest", "group_concat", "hex", "hour", "if", "ifnull", "insert", "instr", "interval",
    "isnull", "json_array_append", "json_array_insert", "json_arrayagg", "json_extract", "json_remove",
    "json_set", "json_type", "lag", "last_day", "last_value", "lcase", "lead", "least", "left", "length", "ln",
    "localtime", "localtimestamp", "locate", "log", "log10", "log2", "lower", "lpad", "ltrim", "make_set",
    "makedate", "maketime", "max", "md5", "median", "mid", "min", "minute", "mod", "month", "monthname", "now",
    "nth_value", "ntile", "nullif", "nvl", "nvl2", "oct", "ord", "percent_rank", "pi", "pow", "power",
    "quarter", "quote", "radians", "rand", "rank", "regexp_instr", "regexp_replace", "regexp_substr", "repeat",
    "replace", "reverse", "right", "round", "row", "row_number", "rpad", "rtrim", "schema", "sec_to_time",
    "second", "session_user", "sha", "sha1", "sha2", "sign", "sin", "soundex", "space", "sqrt", "st_distance",
    "std", "stddev", "stddev_pop", "stddev_samp", "str_to_date", "strcmp", "subdate", "substr", "substring",
    "substring_index", "sum", "sysdate", "system_user", "tan", "time", "time_to_sec", "timediff", "timestamp",
    "to_base64", "to_char", "to_days", "trim", "truncate", "ucase", "unhex", "unix_timestamp", "upper", "user",
    "utc_date", "utc_time", "utc_timestamp", "uuid", "var_pop", "var_samp", "variance", "week", "weekday",
    "weekofyear", "year",
})
_MARIADB_LISTED = frozenset({
    "addtime", "aes_decrypt", "aes_encrypt", "benchmark", "binlog_gtid_pos", "cast", "coercibility",
    "column_check", "column_exists", "column_json", "column_list", "concat_operator_oracle", "connection_id",
    "convert", "crc32", "crc32c", "date_add", "date_sub", "decode_histogram", "decode_oracle", "des_decrypt",
    "des_encrypt", "encrypt", "extract", "extractvalue", "format_pico_time", "found_rows", "get_lock",
    "inet6_aton", "inet6_ntoa", "inet_aton", "inet_ntoa", "is_free_lock", "is_ipv4", "is_ipv4_compat",
    "is_ipv4_mapped", "is_ipv6", "is_used_lock", "json_array", "json_array_intersect", "json_compact",
    "json_contains", "json_contains_path", "json_depth", "json_detailed", "json_equals", "json_exists",
    "json_insert", "json_key_value", "json_keys", "json_length", "json_loose", "json_merge", "json_merge_patch",
    "json_merge_preserve", "json_normalize", "json_object", "json_object_filter_keys", "json_object_to_array",
    "json_objectagg", "json_overlaps", "json_pretty", "json_query", "json_quote", "json_replace",
    "json_schema_valid", "json_search", "json_unquote", "json_valid", "json_value", "kdf", "last_insert_id",
    "lengthb", "load_file", "lpad_oracle", "ltrim_oracle", "master_gtid_wait", "master_pos_wait", "microsecond",
    "name_const", "natural_sort_key", "octet_length", "old_password", "password", "percentile_cont",
    "percentile_disc", "period_add", "period_diff", "position", "random_bytes", "release_all_locks",
    "release_lock", "replace_oracle", "row_count", "rpad_oracle", "rtrim_oracle", "schemas", "sformat", "sleep",
    "substr_oracle", "subtime", "sys_guid", "time_format", "timestampadd", "timestampdiff", "to_seconds",
    "trim_oracle", "uncompress", "uncompressed_length", "updatexml", "uuid_short", "version",
    "wsrep_last_seen_gtid", "wsrep_last_written_gtid", "wsrep_sync_wait_upto_gtid", "yearweek",
})
MARIADB_BUILTINS = _MARIADB_PROBED | _MARIADB_LISTED
# Words that stand before a ``(`` without being a call, and that a server never reads as a function name.
SQL_SYNTAX_WORDS = frozenset({
    "in", "values", "exists", "and", "or", "not", "select", "from", "where", "on", "using", "over", "as", "when", "then",
    "else", "case", "join", "union", "intersect", "except", "by", "having", "limit", "offset", "with", "between", "like",
    "is", "any", "all", "some", "partition", "order", "group", "distinct", "within", "table", "set",
    "end", "recursive", "returning", "cross", "inner", "outer", "natural",     "to", "asc", "desc", "rows", "range", "unbounded", "preceding", "following", })
# Type names that take a size or precision (``CAST(x AS decimal(10, 2))``): a type, not a call.
SQL_TYPE_WORDS = frozenset({
    "decimal", "dec", "numeric", "number", "varchar", "char", "nchar", "varbinary", "binary", "float", "double", "real", "int",
    "integer", "bigint", "smallint", "tinyint", "mediumint", "bit", "datetime", "time", "timestamp",     "text",
})
# Names SQL itself defines (and the syntax forms that look like calls). Snowflake runs these as its own.
SNOWFLAKE_STANDARD = frozenset({
    "count", "sum", "avg", "min", "max", "coalesce", "nullif", "lower", "upper", "length", "char_length", "trim", "ltrim",
    "rtrim", "substring", "concat", "replace", "abs", "ceil", "ceiling", "floor", "round", "sqrt", "power", "mod", "exp",
    "ln", "cast", "extract", "current_date", "current_time", "current_timestamp", "localtime", "localtimestamp",
    "row_number", "rank", "dense_rank", "ntile", "lag", "lead", "first_value", "last_value", "nth_value", "position",
    "stddev", "stddev_pop", "stddev_samp", "variance", "var_pop", "var_samp", "percentile_cont", "percentile_disc",
    "cume_dist", "percent_rank", "overlay", "octet_length", "bit_length", "greatest", "least",
})


def _mariadb_refused(calls: QueryCalls) -> bool:
    for name in calls.names:
        if name in calls.quoted:
            return True
        if name in MARIADB_BUILTINS:
            if name in calls.spaced and name not in SQL_SYNTAX_WORDS:
                return True
        elif name not in SQL_SYNTAX_WORDS and name not in SQL_TYPE_WORDS:
            return True
    return False


def _snowflake_refused(calls: QueryCalls) -> bool:
    for name in calls.names:
        if name in calls.quoted:
            return True
        if name.lower() not in SNOWFLAKE_STANDARD | SQL_SYNTAX_WORDS | SQL_TYPE_WORDS:
            return True
    return False


def refused_calls(statement: str, source_type: str) -> str | None:
    """A refusal when ``statement`` (a MariaDB or Snowflake text) calls a name that is not known to be the database's own;
    ``None`` to run it. PostgreSQL is checked by the database itself (``postgres_call_check``)."""
    if source_type not in ("mariadb", "snowflake"):
        return None
    calls = called_names(statement, source_type)
    if calls is None:
        return CALLS_REFUSED
    refused = _mariadb_refused(calls) if source_type == "mariadb" else _snowflake_refused(calls)
    return CALLS_REFUSED if refused else None


# Run in the query's own transaction before it: a true answer means refuse. Casts go through no search path.
POSTGRES_CAST_CHECK = (
    "SELECT EXISTS ("
    "SELECT 1 FROM pg_catalog.pg_cast c JOIN pg_catalog.pg_proc p ON p.oid = c.castfunc "
    "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
    "WHERE c.castfunc <> 0 AND n.nspname NOT IN ('pg_catalog', 'information_schema')"
    ")"
)
POSTGRES_SEARCH_PATH = "pg_catalog, pg_temp"
OBJECTS_REFUSED = (
    "The query was not run: it reads a view, or a table with row-level security or with a column of a custom type. "
    "Only plain tables can be read on this connector."
)

# What a limited PostgreSQL query may read, checked in the query's own transaction after each referenced relation is
# locked (``LOCK TABLE ... IN ACCESS SHARE MODE`` runs no code of the relation and keeps it from being replaced until the
# transaction ends). ``$1`` and ``$2`` are the schemas and names, exactly as the server spells them. Answers true to
# refuse: a relation that is not found, is not a plain or partitioned table, has row-level security on it (a policy
# runs expressions of its own), has a live column whose type is not in ``pg_catalog`` (the type's functions, casts and
# domain checks are then another role's code), or has such a child (inheritance or partition), whatever its depth.
POSTGRES_RELATION_CHECK = """
WITH RECURSIVE wanted AS (
    SELECT a.s, b.r FROM pg_catalog.unnest($1::pg_catalog.text[]) WITH ORDINALITY AS a(s, i)
    JOIN pg_catalog.unnest($2::pg_catalog.text[]) WITH ORDINALITY AS b(r, j) ON a.i = b.j
), found AS (
    SELECT c.oid FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    JOIN wanted w ON w.s = n.nspname AND w.r = c.relname
), tree(oid) AS (
    SELECT oid FROM found
    UNION
    SELECT i.inhrelid FROM pg_catalog.pg_inherits i JOIN tree t ON i.inhparent = t.oid
)
SELECT (SELECT pg_catalog.count(*) FROM found) <> (SELECT pg_catalog.count(*) FROM wanted)
    OR EXISTS (
        SELECT 1 FROM tree t JOIN pg_catalog.pg_class c ON c.oid = t.oid
        WHERE c.relkind NOT IN ('r', 'p') OR c.relrowsecurity OR c.relforcerowsecurity
            OR EXISTS (
                SELECT 1 FROM pg_catalog.pg_attribute a
                JOIN pg_catalog.pg_type ty ON ty.oid = a.atttypid
                JOIN pg_catalog.pg_namespace tn ON tn.oid = ty.typnamespace
                WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped AND tn.nspname <> 'pg_catalog'
            )
    )
"""

# MariaDB: the metadata lock on each referenced table is taken by a statement that reads no row (``WHERE 0`` stops
# before any row, view definition or function is evaluated) in the query's own transaction, and is kept until it ends;
# only then is the kind of each table read. Only base tables of these engines are read: another engine (CONNECT,
# FEDERATED, SPIDER...) reads from somewhere else.
MARIADB_TABLE_ENGINES = frozenset({"innodb", "myisam", "aria", "memory"})
MARIADB_RELATION_CHECK = (
    "SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE, ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?"
)
UNQUALIFIED_TABLES = "Write each table with its schema, for example schema.table."


# What a limited connector's person is told about a failed query: a fixed text of ours per class of error, never the
# server's text, which code the query runs could write (its class and message are both its own to choose).
_POSTGRES_MESSAGES = {
    "42601": "The query has a syntax error.",
    "42703": "The query uses a column that does not exist.",
    "42P01": "The query uses a table or view that does not exist.",
    "42883": "The query calls a function that does not exist for those argument types.",
    "42702": "The query uses a column name that is ambiguous.",
    "42804": "The query combines values of types that do not match.",
    "42846": "The query casts a value to a type it cannot become.",
    "42803": "The query groups its columns incorrectly.",
    "42P10": "The query refers to a column position that does not exist.",
    "42501": "The query reads something the connector's account may not read.",
    "57014": "The query took too long and was stopped.",
}
_MARIADB_MESSAGES = {
    1064: "The query has a syntax error.",
    1054: "The query uses a column that does not exist.",
    1146: "The query uses a table or view that does not exist.",
    1052: "The query uses a column name that is ambiguous.",
    1305: "The query calls a function that does not exist.",
    1582: "The query calls a function with the wrong number of arguments.",
    1142: "The query reads something the connector's account may not read.",
    1143: "The query reads something the connector's account may not read.",
}


def safe_error_text(error: BaseException, source_type: str) -> str | None:
    """Our own text for the class of ``error``, or ``None`` for a class that has none (the caller then says only that the
    query could not be run). The text of ``error`` is never used."""
    if source_type == "postgres":
        return _POSTGRES_MESSAGES.get(str(getattr(error, "sqlstate", "") or ""))
    if source_type == "mariadb":
        errno = getattr(error, "errno", None)
        args = getattr(error, "args", ())
        if errno is None and args and isinstance(args[0], int):
            errno = args[0]
        return _MARIADB_MESSAGES.get(errno) if isinstance(errno, int) else None
    return None
