"""Execute SQL Query Tool for chatbot agent.

This module provides a tool for executing SQL queries against external data sources
like PostgreSQL, Snowflake, and MariaDB. The tool takes a SQL query and source name,
determines the appropriate client to use, executes the query, and returns
results as markdown.
"""
from __future__ import annotations

import hashlib
import logging
import time
from decimal import Decimal
from typing import Any, Callable, Collection, Dict, List, Optional, TYPE_CHECKING

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.utils.conversation_tasks import register_task
from app.utils.sql_limits import (
    SQL_MAX_ROWS,
    SQL_QUERY_TIMEOUT_S,
    cap_rows,
    friendly_sql_error,
    truncation_note,
)
from app.utils.logger import create_logger
from app.utils.sql_limited_run import CallsRefused, RelationsRefused, TablesUnqualified

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.modules.transformers.blob_storage import BlobStorage

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.address_policy import connector_public_only
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.core.org_context import spawn_in_request
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.error_class import error_text, log_failure

logger = create_logger("execute_query")


def query_log_ref(query: str | None) -> str:
    """How a query appears in logs: a short hash and its length, never its text.

    A query can carry anything the user typed, secrets included, and logs are kept
    longer and read more widely than the chat. The hash still ties the log lines of
    one query together.
    """
    text = query or ""
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]
    return f"sha256={digest} len={len(text)}"

_SQL_CONNECTOR_TYPES = {Connectors.POSTGRESQL.value, Connectors.SNOWFLAKE.value, Connectors.MARIADB.value}
async def has_sql_connector_configured(
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
) -> bool:
    """Return True if the user/org has any configured SQL connector instance."""
    try:
        instances = await graph_provider.get_user_connector_instances(
            collection=CollectionNames.APPS.value,
            user_id=user_id,
            org_id=org_id,
            team_scope=ConnectorScope.TEAM.value,
            personal_scope=ConnectorScope.PERSONAL.value,
        )
        return any(
            str(i.get("type", "")).upper() in _SQL_CONNECTOR_TYPES and bool(i.get("isConfigured"))
            for i in (instances or [])
        )
    except Exception as e:
        logger.warning(f"SQL connector check failed: {error_text(e)}")
        return False


def connector_instances_have_sql(instances: list[dict] | None) -> bool:
    """SQL check over an already-fetched connector-instance list.

    Split out of :func:`has_sql_connector_configured` so a caller that also
    needs the Slack answer can share one query instead of issuing the same
    one twice (see `chat_modes/setup.py`).
    """
    return any(
        str(i.get("type", "")).upper() in _SQL_CONNECTOR_TYPES and bool(i.get("isConfigured"))
        for i in (instances or [])
    )


def agent_knowledge_has_sql_connector(agent_knowledge: Optional[List[Dict[str, Any]]]) -> bool:
    """Return True if the agent's attached knowledge includes a SQL connector.

    The default agent is synthesized with every user connector attached, so this
    is naturally True whenever the org has a SQL connector. Custom agents only
    return True when the user explicitly attached a SQL connector as knowledge.
    """
    if not agent_knowledge:
        return False
    return any(
        isinstance(k, dict) and str(k.get("type", "")).upper() in _SQL_CONNECTOR_TYPES
        for k in agent_knowledge
    )


def sql_connector_instance_ids(instances: list[dict] | None, org_id: str) -> frozenset[str]:
    """IDs of the configured SQL connector instances in *instances* that belong to *org_id*."""
    ids: set[str] = set()
    for instance in instances or []:
        if not isinstance(instance, dict):
            continue
        if str(instance.get("type", "")).upper() not in _SQL_CONNECTOR_TYPES:
            continue
        if not instance.get("isConfigured"):
            continue
        # `get_user_connector_instances` does not filter on org, so apply the tenant check here.
        instance_org_id = instance.get("orgId")
        if instance_org_id and instance_org_id != org_id:
            continue
        instance_id = instance.get("_key") or instance.get("id")
        if instance_id:
            ids.add(str(instance_id))
    return frozenset(ids)


def agent_knowledge_sql_connector_ids(agent_knowledge: list[dict[str, Any]] | None) -> frozenset[str]:

    """Connector IDs of the SQL connectors attached to the agent as knowledge."""
    ids: set[str] = set()
    for k in agent_knowledge or []:
        if not isinstance(k, dict) or str(k.get("type", "")).upper() not in _SQL_CONNECTOR_TYPES:
            continue
        connector_id = str(k.get("connectorId") or "").strip()
        if connector_id:
            ids.add(connector_id)
    return frozenset(ids)


class ExecuteQueryArgs(BaseModel):
    """Required tool args for executing SQL queries."""
    
    query: str = Field(
        ...,
        description="The SQL query to execute against the data source."
    )
    source_name: str = Field(
        ...,
        description="Name of the data source to query (e.g., 'PostgreSQL', 'Snowflake', 'MariaDB'). Case-insensitive."
    )
    connector_id: str = Field(
        ...,
        description=(
            "The connector instance ID identifying which database connector to execute against. "
            "REQUIRED: Extract this from the 'Connector Id' field shown in the record context. "
            "Multiple connectors of the same type (e.g. two PostgreSQL instances) may exist, "
            "so always use the connector_id associated with the tables you are querying."
        ),
    )
    reason: str = Field(
        default="Executing SQL query to retrieve data",
        description="Why this query is needed to answer the user's question."
    )


def _detect_source_type(source_name: str) -> str:
    source_lower = source_name.lower()
    if "postgres" in source_lower:
        return "postgres"
    elif "snowflake" in source_lower:
        return "snowflake"
    elif "mariadb" in source_lower:
        return "mariadb"
    else:
        return "unknown"

import re
def _is_keyword_present(keyword: str, query: str) -> bool:
    """Check if a keyword exists as a standalone word/phrase, not as part of another word."""
    pattern = r'\b' + re.escape(keyword) + r'\b'
    return bool(re.search(pattern, query))


def _last_sql_statement(query: str) -> str:
    """Return the final non-empty statement from a semicolon-delimited query.

    PostgreSQL queries in this module ultimately flow into
    ``PostgreSQLClient.execute_query_raw()``, which uses ``asyncpg``
    ``conn.prepare(query)`` under the hood. Prepared statements there accept
    exactly one SQL statement, so the ad-hoc PostgreSQL execution path keeps
    only the final validated statement before calling the client.

    This helper is intentionally simple: callers only use it after
    `_is_query_safe()` has already accepted the SQL. That validator also splits
    on semicolons, so any query containing semicolons inside literals/comments
    would already be rejected before reaching this point.
    """
    statements = [stmt.strip() for stmt in query.split(";") if stmt.strip()]
    return statements[-1] if statements else query.strip()


def _is_query_safe(query: str) -> tuple[bool, str]:
    """Validate that query is read-only across all SQL dialects.

    Returns:
        (is_safe, error_message) tuple
    """
    # Imported here to avoid an import cycle.
    from app.agents.actions.util.read_only_sql import (
        MAX_SQL_CHARS,
        calls_side_effect_function,
        split_values_from_words,
    )

    # The side-effect scan reads the whole text, so text it won't read is refused, not half-checked.
    if len(query) > MAX_SQL_CHARS:
        return False, "Blocked: the statement is too long to check"

    # The checks below look for whole words, and `1.0INTO` has no word boundary before INTO.
    query_upper = split_values_from_words(query).upper().strip()

    # Remove comments and extra whitespace
    query_clean = ' '.join(query_upper.split())

    # Dangerous keywords that should never appear (cross-dialect)
    dangerous_keywords = [
        # DML write operations
        'INSERT', 'UPDATE', 'DELETE', 'MERGE', 'REPLACE', 'UPSERT',
        # DDL operations
        'DROP', 'CREATE', 'ALTER', 'TRUNCATE', 'RENAME',
        # DCL operations
        'GRANT', 'REVOKE',
        # Procedure/function execution
        'EXEC', 'EXECUTE', 'CALL', 'DO',
        # File operations (MySQL, PostgreSQL)
        'OUTFILE', 'DUMPFILE', 'LOAD_FILE', 'LOAD DATA', 'LOAD XML',
        # Copy operations (PostgreSQL, Snowflake)
        'COPY', 'PUT', 'GET', 'REMOVE',
        # System operations
        'SHUTDOWN', 'KILL', 'RESET MASTER', 'RESET SLAVE',
        # Transaction control (potentially dangerous with write access)
        'COMMIT', 'ROLLBACK', 'SAVEPOINT', 'BEGIN', 'START TRANSACTION',
        # Lock operations
        'LOCK', 'UNLOCK',
        # Import/Export (SQL Server, Oracle)
        'BULK INSERT', 'OPENROWSET', 'OPENDATASOURCE',
        # External operations (Oracle)
        'UTL_FILE', 'DBMS_',
        # Snowflake specific dangerous operations
        'CLONE', 'SWAP', 'UNDROP',
        # BigQuery specific
        'EXPORT DATA',
        # Administrative commands. ANALYZE/ANALYSE (also as an EXPLAIN option) runs the statement.
        'VACUUM', 'ANALYZE', 'ANALYSE', 'REINDEX', 'CLUSTER',
        # Security bypass attempts
        'PRAGMA', 'SET SQL_LOG_BIN', 'SET GLOBAL',
    ]

    for keyword in dangerous_keywords:
        if _is_keyword_present(keyword, query_clean):
            return False, f"Blocked: Query contains prohibited keyword '{keyword}'"

    # Check for semicolon followed by dangerous statements (stacked queries)
    if ';' in query_clean:
        statements = query_clean.split(';')
        for stmt in statements:
            stmt = stmt.strip()
            if not stmt:
                continue
            if not any(stmt.startswith(start) for start in [
                'SELECT', 'SHOW', 'DESCRIBE', 'DESC', 'EXPLAIN', 'WITH'
            ]):
                return False, "Blocked: Multi-statement queries must all be read-only"

    # Ensure query starts with allowed read-only operations
    allowed_starts = [
        # Standard SQL
        'SELECT', 'SHOW', 'DESCRIBE', 'DESC', 'EXPLAIN', 'WITH',
        # PostgreSQL specific
        'TABLE',
        # MySQL specific
        'CHECK',
        # Snowflake specific
        'LIST',
        # SQL Server specific
        'DBCC',
        # Oracle specific
        'DUMP',
        # Multiple dialects
        'VALUES',
    ]

    if not any(query_clean.startswith(start) for start in allowed_starts):
        return False, f"Blocked: Query must start with read-only operation. Got: {query_clean.split()[0] if query_clean else 'empty'}"

    # Additional check: Detect write operations even inside CTEs or subqueries
    dangerous_patterns = [
        'INSERT INTO',
        'INSERT OVERWRITE',  # Hive/Spark
        'UPDATE SET',
        'UPDATE ',
        'DELETE FROM',
        'DELETE WHERE',
        'MERGE INTO',
        'REPLACE INTO',
    ]

    for pattern in dangerous_patterns:
        if _is_keyword_present(pattern, query_clean):
            return False, f"Blocked: Query contains write operation pattern '{pattern}'"

    # Detect xp_ stored procedures (SQL Server - can be dangerous)
    if _is_keyword_present('XP_', query_clean):
        return False, "Blocked: SQL Server extended stored procedures (xp_) are not allowed"

    # Detect eval/execute dynamic SQL attempts
    dynamic_sql_patterns = ['EXEC(', 'EXECUTE(', 'SP_EXECUTESQL', 'EXEC @', 'EXECUTE @']
    for pattern in dynamic_sql_patterns:
        if pattern in query_clean:
            return False, "Blocked: Dynamic SQL execution is not allowed"

    if calls_side_effect_function(query):
        return False, "Blocked: this statement calls a function that is not a plain read"

    return True, ""


# What MariaDB does not run: quoted text, line comments and plain block comments. Read in one pass, so that a quote inside
# a comment, or a comment mark inside quotes, opens nothing. ASCII: MariaDB starts no comment at ``--`` and a no-break space.
_MARIADB_INERT_RE = re.compile(
    r"""'(?:[^']|'')*+'|"(?:[^"]|"")*+"|`(?:[^`]|``)*+`|\#[^\n]*|--(?=[\s\x00-\x1f\x7f]|\Z)[^\n]*|/\*(?!!|M!)(?:[^*]|\*(?!/))*+(?:\*/|\Z)""", re.DOTALL | re.ASCII,
)


def _has_versioned_comment(statement: str) -> bool:
    """Whether *statement* holds a comment that MariaDB runs as code (``/*! */``, ``/*M! */``).

    ``_is_query_safe`` looks for whole words, and a version number right before a word hides it from that check. A
    backslash can move the end of a quote, so text with one is judged as written, unless it stands in a comment only. So is
    text with a ``[`` outside quotes: it opens a name in one of MariaDB's modes, where a quote inside the name opens nothing.
    """
    code = _MARIADB_INERT_RE.sub(lambda m: m[0] if m[0][0] in "'\"`" and "\\" in m[0] else " ", statement)
    if "\\" in code or "[" in code:
        code = statement
    return "/*!" in code or "/*M!" in code


def _results_to_markdown(columns: List[str], rows: List[tuple]) -> str:
    """Convert query results to a markdown table.
    
    Args:
        columns: List of column names
        rows: List of row tuples
        
    Returns:
        Markdown formatted table string
    """
    if not columns:
        return "_No results returned._"
    
    if not rows:
        return f"_Query executed successfully but returned no rows._\n\nColumns: {', '.join(columns)}"
    
    # Limit rows for readability
    max_rows = 100
    truncated = len(rows) > max_rows
    display_rows = rows[:max_rows]
    
    # Build markdown table
    lines = []
    
    # Header row
    header = "| " + " | ".join(str(col) for col in columns) + " |"
    lines.append(header)
    
    # Separator row
    separator = "| " + " | ".join("---" for _ in columns) + " |"
    lines.append(separator)
    
    # Data rows
    for row in display_rows:
        # Handle None values and escape pipe characters
        formatted_cells = []
        for cell in row:
            if cell is None:
                formatted_cells.append("NULL")
            else:
                # Convert to string and escape pipes
                cell_str = str(cell).replace("|", "\\|")
                # Truncate very long values
                if len(cell_str) > 100:
                    cell_str = cell_str[:97] + "..."
                formatted_cells.append(cell_str)
        
        line = "| " + " | ".join(formatted_cells) + " |"
        lines.append(line)
    
    result = "\n".join(lines)
    
    if truncated:
        result += f"\n\n_Showing {max_rows} of {len(rows)} total rows._"
    else:
        result += f"\n\n_Total: {len(rows)} rows._"
    
    return result


async def _run_limited(client: Any, query: str, source_type: str) -> tuple[list[str], list[Any]]:  # noqa: ANN401
    """Run ``query`` on a connector that limits tables: the tables it reads are locked and checked in its own
    transaction first (``app.utils.sql_limited_run``). A query whose tables cannot be resolved is refused."""
    from app.utils.sql_limited_run import run_limited_mariadb, run_limited_postgres
    from app.utils.sql_tables import query_relations

    relations = query_relations(query, source_type)
    if relations is None:
        raise RelationsRefused
    runner = run_limited_postgres if source_type == "postgres" else run_limited_mariadb
    return await runner(client, query, relations, timeout_s=SQL_QUERY_TIMEOUT_S, max_rows=SQL_MAX_ROWS + 1)


def _log_query_failure(error: BaseException, source_type: str, connector_id: str | None) -> None:
    """Log a failed query without the database's text, which can quote a value of the query or of a row."""
    log_failure(
        logger, "sql_query.failed", error, level=logging.ERROR, include_error_text=False, stacklevel=2,
        source_type=source_type, connector_id=connector_id, sqlstate=getattr(error, "sqlstate", None),
    )


def _limited_failure(label: str, error: BaseException, source_type: str) -> dict[str, Any]:
    """The answer to a failed query on a connector that limits tables: the error class is logged, not its text, and the
    person is shown a fixed text of ours for that class, never the database's text."""
    from app.utils.sql_call_check import (
        CALLS_REFUSED,
        GENERIC_ERROR,
        OBJECTS_REFUSED,
        UNQUALIFIED_TABLES,
        safe_error_text,
    )

    logger.error("%s query execution failed: %s", label, type(error).__name__)
    if isinstance(error, RelationsRefused):
        return {"ok": False, "error": OBJECTS_REFUSED}
    if isinstance(error, TablesUnqualified):
        return {"ok": False, "error": UNQUALIFIED_TABLES}
    if isinstance(error, CallsRefused):
        return {"ok": False, "error": CALLS_REFUSED}
    safe = safe_error_text(error, source_type)
    return {"ok": False, "error": f"{label} query failed: {safe}" if safe else GENERIC_ERROR}


class _LimitedClient:
    """The PostgreSQL client of a connector that limits tables. The executor's own call goes through ``_run_limited``,
    so the tables are checked and locked for exactly the text that runs."""

    def __init__(self, client: Any, source_type: str) -> None:  # noqa: ANN401
        self._client = client
        self._source_type = source_type

    async def connect(self) -> None:
        await self._client.connect()

    async def close(self) -> None:
        await self._client.close()

    async def execute_read_only_query(self, query: str, **_: Any) -> tuple[list[str], list[Any]]:  # noqa: ANN401
        return await _run_limited(self._client, query, self._source_type)

    execute_query_raw = execute_read_only_query


async def _execute_postgres_query(
    query: str,
    config_service: "ConfigurationService",
    connector_instance_id: Optional[str] = None,
    *,
    public_only: bool = True,
    limited: bool = False,
) -> Dict[str, Any]:
    """Execute a query against PostgreSQL.
    
    Args:
        query: SQL query to execute
        config_service: Configuration service for retrieving connection details
        connector_instance_id: Optional connector instance ID
        public_only: Connect to public addresses only (a personal connector)
        limited: The connector limits which tables a person may read: the query runs with only ``pg_catalog`` on its
            search path (its tables carry their schema), and database errors are kept from the person
        
    Returns:
        Dict with 'ok', 'columns', 'rows' or 'error'
    """
    logger.info(f"[_execute_postgres_query] Starting execution with connector_id={connector_instance_id}")
    
    try:
        from app.sources.client.postgres.postgres import PostgreSQLClientBuilder
        
        logger.debug("[_execute_postgres_query] Building client from services...")
        client_builder = await PostgreSQLClientBuilder.build_from_services(
            logger=logger,
            config_service=config_service,
            connector_instance_id=connector_instance_id,
            public_only=public_only,
        )
        
        client = client_builder.get_client()
        logger.debug(f"[_execute_postgres_query] Client built: {client.get_connection_info()}")

        # Ad-hoc query path: a fresh client is built per call and torn down after.
        # A multi-connection pool would just open extra TCP connections we never use.
        client.resize_pool(min_pool_size=1, max_pool_size=1)

        connection_info = client.get_connection_info()
        logger.debug(f"[_execute_postgres_query] Connecting to PostgreSQL: host={connection_info.get('host')}, port={connection_info.get('port')}, database={connection_info.get('database')}, user={connection_info.get('user')}")
        logger.info(
            f"[_execute_postgres_query] Executing query {query_log_ref(query)} "
            f"connector_id={connector_instance_id}"
        )
        query_to_execute = _last_sql_statement(query)
        if query_to_execute != query.strip():
            logger.warning(
                "[_execute_postgres_query] Multi-statement query detected; "
                "executing only the final statement"
            )
        if limited:
            client = _LimitedClient(client, "postgres")
        await client.connect()
        try:
            columns, rows = await client.execute_query_raw(
                query_to_execute, timeout_s=SQL_QUERY_TIMEOUT_S, max_rows=SQL_MAX_ROWS + 1
            )
        finally:
            await client.close()

        logger.info(f"[_execute_postgres_query] Query returned {len(columns)} columns, {len(rows)} rows")

        if rows:
            logger.debug(f"[_execute_postgres_query] Row types: {[type(cell).__name__ for cell in rows[0]]}")
        else:
            logger.warning(
                f"[_execute_postgres_query] Query {query_log_ref(query)} returned no rows "
                f"(database {connection_info.get('database')} on {connection_info.get('host')})"
            )

        result = {
            "ok": True,
            "columns": columns,
            "rows": rows,
        }
        logger.info(f"[_execute_postgres_query] Returning result with ok=True")
        return result
            
    except Exception as e:
        if limited:
            return _limited_failure("PostgreSQL", e, "postgres")
        _log_query_failure(e, "postgres", connector_instance_id)
        return {
            "ok": False,
            "error": f"PostgreSQL query failed: {friendly_sql_error(str(e))}"
        }


async def _execute_snowflake_query(
    query: str,
    config_service: "ConfigurationService",
    connector_instance_id: Optional[str] = None,
    *,
    public_only: bool = True,
    limited: bool = False,
) -> Dict[str, Any]:
    """Execute a query against Snowflake through the SQL API.

    Snowflake has no read-only transaction: what keeps this read-only is the
    query check, the API's one-statement-per-request default and the
    connector's role.

    Returns:
        Dict with 'ok', 'columns', 'rows' or 'error'
    """
    if limited:
        from app.utils.sql_call_check import refused_calls

        refusal = refused_calls(query, "snowflake")
        if refusal:
            return {"ok": False, "error": refusal}
    try:
        from app.sources.external.snowflake.warehouse import connector_runner

        async with connector_runner(
            logger=logger,
            config_service=config_service,
            connector_id=connector_instance_id,
            query_tag="pipeshub:agent",
            public_only=public_only,
        ) as runner:
            result = await runner.run(
                query, timeout_s=SQL_QUERY_TIMEOUT_S, max_rows=SQL_MAX_ROWS + 1,
            )

        return {
            "ok": True,
            "columns": result.column_names,
            "rows": result.rows,
        }

    except Exception as e:
        if limited:
            return _limited_failure("Snowflake", e, "snowflake")
        _log_query_failure(e, "snowflake", connector_instance_id)
        return {
            "ok": False,
            "error": f"Snowflake query failed: {friendly_sql_error(str(e))}"
        }


async def _execute_mariadb_query(
    query: str,
    config_service: "ConfigurationService",
    connector_instance_id: Optional[str] = None,
    *,
    public_only: bool = True,
    limited: bool = False,
) -> Dict[str, Any]:
    """Execute a query against MariaDB.
    
    Args:
        query: SQL query to execute
        config_service: Configuration service
        connector_instance_id: Optional connector instance ID
        public_only: Connect to public addresses only (a personal connector)
        limited: The connector limits which tables a person may read: only MariaDB's own functions may be called, and
            database errors are kept from the person
        
    Returns:
        Dict with 'ok', 'columns', 'rows' or 'error'
    """
    if limited:
        from app.utils.sql_call_check import refused_calls

        refusal = refused_calls(query, "mariadb")
        if refusal:
            return {"ok": False, "error": refusal}
    if _has_versioned_comment(query):
        return {"ok": False, "error": "Blocked: on MariaDB, write the statement without '/*! */' comments."}
    try:
        from app.sources.client.mariadb.mariadb import MariaDBClientBuilder

        logger.debug("[_execute_mariadb_query] Building client from services...")
        client_builder = await MariaDBClientBuilder.build_from_services(
            logger=logger,
            config_service=config_service,
            connector_instance_id=connector_instance_id,
            public_only=public_only,
        )

        client = client_builder.get_client()
        logger.debug(f"[_execute_mariadb_query] Client built: {client.get_connection_info()}")

        # Ad-hoc query path: a fresh client is built per call and torn down after.
        # Keep the pool capped at one connection for this one-shot execution.
        client.resize_pool(max_size=1)

        connection_info = client.get_connection_info()
        logger.debug(
            "[_execute_mariadb_query] Connecting to MariaDB: "
            f"host={connection_info.get('host')}, "
            f"port={connection_info.get('port')}, "
            f"database={connection_info.get('database')}, "
            f"user={connection_info.get('user')}"
        )
        logger.info(
            f"[_execute_mariadb_query] Executing query {query_log_ref(query)} "
            f"connector_id={connector_instance_id}"
        )

        if limited:
            async with client:
                columns, rows = await _run_limited(client, query, "mariadb")
        else:
            # In a read-only transaction: the check of the text cannot tell whether a stored function writes.
            try:
                columns, rows, _ = await client.execute_read_only_query(
                    query, timeout_s=SQL_QUERY_TIMEOUT_S, max_rows=SQL_MAX_ROWS + 1,
                )
            finally:
                await client.close()  # it holds the certificate authority's file, also without a pool

        logger.info(
            f"[_execute_mariadb_query] Query returned {len(columns)} columns, {len(rows)} rows"
        )

        return {
            "ok": True,
            "columns": columns,
            "rows": rows,
        }
    except Exception as e:
        if limited:
            return _limited_failure("MariaDB", e, "mariadb")
        _log_query_failure(e, "mariadb", connector_instance_id)
        return {
            "ok": False,
            "error": f"MariaDB query failed: {friendly_sql_error(str(e))}"
        }


# An empty result on a filter against a literal copied from the question was
# answered as a confident "none" when the stored spelling or case differed.
_IDENTIFIER_PART = r'(?:"(?:[^"]|"")+"|`[^`]+`|[A-Za-z_]\w*)'
_TEXT_LITERAL_FILTER = re.compile(
    rf"((?<![\w\"`]){_IDENTIFIER_PART}(?:\.{_IDENTIFIER_PART})*)\s*(?:=|\bI?LIKE\b)\s*'((?:[^']|'')+)'",
    re.IGNORECASE,
)
_PREDICATE_START = re.compile(r"\b(?:WHERE|HAVING|ON)\b", re.IGNORECASE)
_NUMBER = re.compile(r"\s*[-+]?\d+(?:\.\d+)?\s*")


def _empty_result(rows: list[Any]) -> bool:
    """No rows, or one row of only zeros and NULLs (a COUNT or SUM over nothing)."""
    if not rows:
        return True
    if len(rows) > 1:
        return False
    values = rows[0].values() if isinstance(rows[0], dict) else rows[0]
    return all(
        value is None or (isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) and value == 0)
        for value in values
    )


def _zero_row_note(query: str, source_type: str, rows: list[Any]) -> str | None:
    """A note when an empty result filtered on a text literal; ``None`` otherwise."""
    # Escapes, dollar quoting and comments make a regex misread where literals and
    # filters are; the note is optional, so skip those queries.
    if not _empty_result(rows) or any(mark in query for mark in ("\\", "$", "--", "/*")):
        return None
    if source_type == "postgres":  # only the last statement runs there
        query = query.rstrip().rstrip(";").rsplit(";", 1)[-1]
    predicates = _PREDICATE_START.search(query)
    if not predicates:
        return None
    for match in _TEXT_LITERAL_FILTER.finditer(query, predicates.start()):
        column, literal = match.group(1), match.group(2).replace("''", "'").strip("%")
        if column.upper() != "NOT" and not _NUMBER.fullmatch(literal):
            break
    else:
        return None
    # LOWER on both sides, in the database, is case-insensitive in every dialect and collation.
    pattern = literal[:20].replace("'", "''")
    return (
        f"The result has no rows, or only zeros and NULLs. If rows were expected, the filter "
        f"{column} = '{literal}' may not match the stored value, which can differ in spelling, "
        f"case or abbreviation: look it up first (e.g. SELECT {column}, COUNT(*) ... WHERE "
        f"LOWER({column}) LIKE LOWER('%{pattern}%') GROUP BY {column}) and rerun with the stored "
        "value before reporting the result."
    )


async def _execute_query_impl(
    query: str,
    source_name: str,
    config_service: "ConfigurationService",
    connector_instance_id: Optional[str] = None,
    *,
    public_only: bool = True,
    limited: bool = False,
) -> Dict[str, Any]:
    """Main implementation for executing SQL queries.
    
    Args:
        query: SQL query to execute
        source_name: Name of the data source
        config_service: Configuration service
        connector_instance_id: Connector instance ID (should be provided by the agent
            from the record context; required when multiple connectors of the same
            type exist)
        limited: The connector limits which tables a person may read (see ``_execute_postgres_query``)
        
    Returns:
        Dict with 'ok', 'markdown_result' or 'error'
    """
    is_safe, error_msg = _is_query_safe(query)
    if not is_safe:
        logger.warning(f"Query blocked for security: {error_msg}")
        return {
            "ok": False,
            "error": error_msg
        }
    source_type = _detect_source_type(source_name)
    
    if source_type == "unknown":
        return {
            "ok": False,
            "error": f"Unknown data source type: '{source_name}'. Supported types: PostgreSQL, Snowflake, MariaDB."
        }
    
    connector_instance_id = (connector_instance_id or "").strip() or None
    if not connector_instance_id:
        logger.warning(
            "No connector_instance_id provided for source_type=%s. "
            "The underlying client will attempt default config resolution, "
            "which may fail or target the wrong instance when multiple connectors exist.",
            source_type,
        )
    
    logger.info(
        f"Executing {source_type} query {query_log_ref(query)} connector_id={connector_instance_id}"
    )
    
    # Execute query based on source type
    if source_type == "postgres":
        result = await _execute_postgres_query(
            query=query,
            config_service=config_service,
            connector_instance_id=connector_instance_id,
            public_only=public_only,
            limited=limited,
        )
    elif source_type == "snowflake":
        result = await _execute_snowflake_query(
            query=query,
            config_service=config_service,
            connector_instance_id=connector_instance_id,
            public_only=public_only,
            limited=limited,
        )
    elif source_type == "mariadb":
        result = await _execute_mariadb_query(
            query=query,
            config_service=config_service,
            connector_instance_id=connector_instance_id,
            public_only=public_only,
            limited=limited,
        )
    else:
        return {
            "ok": False,
            "error": f"Source type '{source_type}' is not yet implemented."
        }
    
    # Convert results to markdown
    if result.get("ok"):
        columns = result.get("columns", [])
        rows, rows_cut = cap_rows(result.get("rows", []))
        
        logger.info(f"[_execute_query_impl] Converting to markdown: {len(columns)} cols, {len(rows)} rows")

        markdown = _results_to_markdown(columns, rows)

        logger.info(f"[_execute_query_impl] Markdown generated (length={len(markdown)})")
        
        final_result = {
            "ok": True,
            "markdown_result": markdown,
            "row_count": len(rows),
            "column_count": len(columns),
            "raw_columns": columns,
            "raw_rows": rows,
        }
        if rows_cut:
            final_result["rows_cut_at"] = SQL_MAX_ROWS
            final_result["markdown_result"] += f"\n\n_{truncation_note()}_"
        zero_rows = _zero_row_note(query, source_type, rows)
        if zero_rows:
            final_result["markdown_result"] += f"\n\n_{zero_rows}_"
        logger.info(f"[_execute_query_impl] Final result: ok=True, row_count={len(rows)}, column_count={len(columns)}")
        return final_result
    else:
        # Without the text: the database's own can quote a value of the query or of a row.
        logger.warning("[_execute_query_impl] Query failed, returning error")
        return result


async def _connector_is_accessible(
    graph_provider: IGraphDBProvider | None,
    connector_id: str,
    user_id: str,
    org_id: str,
) -> bool:
    """The query runs with the connector's own credentials, so the connector must
    be one of the caller's org that the user can reach."""
    if graph_provider is None or not org_id:
        return False
    from app.utils.chat_helpers import accessible_node_ids

    app = await graph_provider.get_document(connector_id, CollectionNames.APPS.value)
    if not app or app.get("orgId") != org_id:
        return False
    return connector_id in await accessible_node_ids(graph_provider, {connector_id}, user_id, org_id)


async def _connector_is_public_only(graph_provider: IGraphDBProvider | None, connector_id: str) -> bool:
    """Whether the connector may reach public addresses only: any scope but team. Unknown is."""
    return await connector_public_only(graph_provider, connector_id)


def schedule_result_csv(
    result: dict[str, Any],
    *,
    columns: list[str] | None,
    rows: list[tuple] | None,
    blob_store: Optional["BlobStorage"],
    graph_provider: IGraphDBProvider,
    config_service: "ConfigurationService",
    org_id: str | None,
    user_id: str | None,
    conversation_id: str | None,
    run_id: str | None,
) -> None:
    """Save a query's full result rows as a CSV file of the conversation, in the background, when
    all prerequisites are met. `user_id` owns the file; `run_id` is the turn that read the rows."""
    resolved_blob_store = blob_store
    if not conversation_id:
        logger.warning("Cannot register background CSV export task: conversation_id is missing")
    if not org_id:
        logger.warning("Cannot register background CSV export task: org_id is missing")
    if not resolved_blob_store:
        from app.modules.transformers.blob_storage import BlobStorage

        resolved_blob_store = BlobStorage(
            logger=logger,
            config_service=config_service,
            graph_provider=graph_provider,
        )
    if (
        result.get("ok")
        and columns
        and rows
        and conversation_id
        and resolved_blob_store
        and org_id
    ):
        from app.sandbox.artifact_upload import save_query_result_csv

        task = spawn_in_request(save_query_result_csv(
            blob_store=resolved_blob_store,
            graph_provider=graph_provider,
            org_id=org_id,
            user_id=user_id,
            conversation_id=conversation_id,
            columns=columns,
            rows=rows,
            file_name=f"query_result_{int(time.time())}{'_first_%d_rows' % SQL_MAX_ROWS if result.get('rows_cut_at') else ''}.csv",
            source_tool="sql.execute_sql_query",
            run_id=run_id,
        ))
        register_task(conversation_id, task)


def create_execute_query_tool(
    config_service: "ConfigurationService",
    graph_provider: Optional["IGraphDBProvider"] = None,
    org_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    blob_store: Optional["BlobStorage"] = None,
    user_id: str | None = None,
    run_id: str | None = None,
    *,
    allowed_connector_ids: Collection[str],
    artifact_owner_user_id: str | None = None,
) -> Callable:
    """Factory function to create the execute_query tool with runtime dependencies.
    
    Args:
        config_service: Configuration service for retrieving connection details
        graph_provider: GraphDB service: checks the user can reach the connector,
            and backs the BlobStorage fallback
        org_id: The caller's organization: scopes the connector check and the CSV export
        conversation_id: Optional conversation ID for background CSV export
        blob_store: Optional blob storage for saving full result CSVs
        user_id: Whose connector access is checked, and the CSV export's owner
            unless ``artifact_owner_user_id`` is given; without either the
            export has no artifact record and so no download link on local storage
        run_id: Node-minted runId of the turn; stamped on the CSV artifact so
            later reads can be checked against the turn that produced it
        allowed_connector_ids: The only connector instance IDs the tool may
            query. The query runs with the connector's stored credentials, so
            any other ID (or none) is rejected before a client is built.
        artifact_owner_user_id: Owner of the CSV export when it is not ``user_id``
            (a service-account agent's run, owned by the person chatting).
        
    Returns:
        A langchain tool for executing SQL queries
    """
    allowed = frozenset(allowed_connector_ids)
    
    @tool("execute_sql_query", args_schema=ExecuteQueryArgs)
    async def execute_sql_query_tool(
        query: str,
        source_name: str,
        connector_id: str = "",
        reason: str = "Executing SQL query to retrieve data",
    ) -> Dict[str, Any]:
        """Execute a read-only SQL query against an external data source.

        Runs against the **live** database instance (not indexed rows). The
        `connector_id` and table schema come from the indexed `SQL_TABLE` record
        shown in context — use that schema to construct the query. This tool is
        distinct from `mariadb__execute_query`: use this when an indexed
        SQL_TABLE record provides the connector context.

        Supported sources: PostgreSQL, Snowflake, MariaDB.

        IMPORTANT — connector_id is required:
        - Each table in the context includes a 'Connector Id' field.
        - You MUST pass the connector_id associated with the tables you are querying.
        - Multiple connectors of the same database type may exist; the connector_id
          ensures the query runs against the correct instance.

        Orchestration rules:
        - One connector per call. If tables live in different connectors, make
          separate calls and merge results yourself.
        - Only SELECT / read-only queries are allowed.

        Args:
            query: The SQL query to execute (SELECT queries only for safety)
            source_name: Name of the data source (e.g., 'PostgreSQL', 'Snowflake', 'MariaDB')
            connector_id: Connector instance ID from the record context (required)
            reason: Explanation of why this query is needed
            
        Returns:
            {
                "ok": true,
                "markdown_result": "| col1 | col2 |\\n|---|---|\\n| val1 | val2 |",
                "row_count": N,
                "column_count": M
            }
            or {"ok": false, "error": "..."}
        """
        logger.info(
            "[execute_sql_query_tool] Called with source_name=%s, connector_id=%s",
            source_name,
            connector_id,
        )
        logger.debug(f"[execute_sql_query_tool] Query {query_log_ref(query)}")

        connector_id = (connector_id or "").strip()
        if not connector_id:
            return {
                "ok": False,
                "error": "connector_id is required: pass the Connector Id of the SQL_TABLE record in context.",
            }
        if connector_id not in allowed:
            logger.warning(
                "[execute_sql_query_tool] Rejected connector_id=%r: not attached to this agent",
                connector_id,
            )
            return {
                "ok": False,
                "error": (
                    f"connector_id {connector_id!r} is not one of the SQL connectors available "
                    "to this agent. Use the 'Connector Id' shown on the table record you are querying."
                ),
            }

        try:
            if not await _connector_is_accessible(graph_provider, connector_id, user_id or "", org_id or ""):
                return {"ok": False, "error": f"Connector {connector_id!r} is not available to you."}
            from app.edition_services import sql_statement_run
            from app.utils.sql_table_guard import refuse_unlisted_tables

            # The installed guard may limit which tables this person's queries read (the default allows all). It reads
            # the text that runs (``sql_statement_run``).
            source_type = _detect_source_type(source_name)
            refusal = await refuse_unlisted_tables(
                query=sql_statement_run(query, source_type),
                source_type=source_type,
                graph_provider=graph_provider,
                org_id=org_id or "",
                user_id=user_id or "",
                connector_id=connector_id,
            )
            if refusal:
                logger.warning("[execute_sql_query_tool] Query refused by the table check for connector=%s", connector_id)
                return {"ok": False, "error": refusal}

            from app.modules.agents.privacy.ledger import note_shown
            from app.utils.sql_table_guard import get_sql_table_guard

            # A connector with limits runs its queries with the names they call checked and its tables written with their schema;
            # one with none runs as before.
            guard = get_sql_table_guard()
            limited = guard.active and await guard.limits_tables(
                graph_provider=graph_provider, org_id=org_id or "", user_id=user_id or "", connector_id=connector_id,
            )

            if limited and source_type == "postgres":
                from app.utils.sql_call_check import UNQUALIFIED_TABLES

                qualified = await guard.qualify_tables(
                    graph_provider=graph_provider, org_id=org_id or "", user_id=user_id or "", connector_id=connector_id,
                    query=sql_statement_run(query, source_type),
                )
                if qualified is None:
                    return {"ok": False, "error": UNQUALIFIED_TABLES}
                query = qualified

            # Live rows read with the connector's own credentials: whoever may reach the connector may see them.
            note_shown(nodes=[connector_id])

            result = await _execute_query_impl(
                query=query,
                source_name=source_name,
                config_service=config_service,
                connector_instance_id=connector_id,
                public_only=await _connector_is_public_only(graph_provider, connector_id),
                limited=limited,
            )
            
            logger.info(f"[execute_sql_query_tool] Got result: ok={result.get('ok')}, row_count={result.get('row_count')}, column_count={result.get('column_count')}")
            if not result.get('ok'):
                logger.warning("[execute_sql_query_tool] Error in result")

            raw_columns = result.pop("raw_columns", None)
            raw_rows = result.pop("raw_rows", None)
            from app.modules.agents.sql_extension import get_sql_extension

            await get_sql_extension().keep_query_result(
                result,
                columns=raw_columns,
                rows=raw_rows,
                source_name=source_name,
                blob_store=blob_store,
                graph_provider=graph_provider,
                config_service=config_service,
                org_id=org_id,
                user_id=user_id,
                artifact_owner_user_id=artifact_owner_user_id,
                conversation_id=conversation_id,
                run_id=run_id,
                logger=logger,
            )

            return result
        except Exception as e:
            logger.exception("execute_sql_query_tool failed")
            return {
                "ok": False,
                "error": f"Query execution failed: {str(e)}"
            }
    
    return execute_sql_query_tool
