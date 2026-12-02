"""The check a live SQL query passes before it runs, and which tables a person may be shown.

``get_sql_table_guard()`` returns the guard the running edition installs (see
``app.edition_services.sql_table_guard``). ``SqlTableGuard`` is the default: it allows every table and
changes nothing, so the SQL tool behaves exactly as it did without a guard. An edition that limits who may
read which table overrides what it limits.

Imports stay lazy: ``app.edition_services`` is imported early.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Collection

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["ParsedQuery", "SqlTableGuard", "TableName", "default_sql_table_guard", "get_sql_table_guard"]


@dataclass(frozen=True)
class TableName:
    """A table as a query names it: ``catalog.schema.name``, the first two as written or ``None``."""

    name: str
    schema: str | None = None
    catalog: str | None = None


@dataclass(frozen=True)
class ParsedQuery:
    """What a query reads. ``tables`` are the real tables (a name that refers to a ``WITH`` query is not one).
    ``functions`` are functions that read tables or files on their own (``query_to_xml``, ``dblink``...)."""

    tables: tuple[TableName, ...] = ()
    functions: tuple[str, ...] = ()


class SqlTableGuard:
    """The default guard: every table is allowed."""

    #: Whether this guard looks at queries at all. A guard that does not is never given one to parse.
    active: bool = False

    async def check(
        self,
        *,
        graph_provider: IGraphDBProvider | None,
        org_id: str,
        user_id: str,
        connector_id: str,
        parsed: ParsedQuery | None,
    ) -> str | None:
        """A refusal the caller may be shown, or ``None`` to run the query. ``parsed`` is ``None`` when the query
        could not be parsed into tables (a guard that limits tables must refuse then). Default: run it."""
        return None

    async def visible_table_ids(
        self,
        *,
        graph_provider: IGraphDBProvider | None,
        org_id: str,
        user_id: str,
        connector_id: str,
        table_ids: Collection[str],
    ) -> set[str]:
        """The record ids among ``table_ids`` (tables of ``connector_id``) the person may be shown: in a list,
        a count or a column guide. Default: all of them."""
        return set(table_ids)


_DEFAULT = SqlTableGuard()


def default_sql_table_guard() -> SqlTableGuard:
    return _DEFAULT


def get_sql_table_guard() -> SqlTableGuard:
    from app import edition_services

    return edition_services.sql_table_guard()


async def refuse_unlisted_tables(
    *,
    query: str,
    source_type: str,
    graph_provider: IGraphDBProvider | None,
    org_id: str,
    user_id: str,
    connector_id: str,
    guard: SqlTableGuard | None = None,
) -> str | None:
    """Run the installed guard on ``query``. A refusal, or ``None`` to run it. The query is parsed only when the
    guard looks at queries, so the default costs nothing."""
    guard = guard or get_sql_table_guard()
    if not guard.active:
        return None
    from app.utils.sql_tables import parse_query_tables

    parsed: Any = parse_query_tables(query, source_type)
    return await guard.check(
        graph_provider=graph_provider, org_id=org_id, user_id=user_id, connector_id=connector_id, parsed=parsed,
    )
