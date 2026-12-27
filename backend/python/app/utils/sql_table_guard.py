"""The check a live SQL query passes before it runs, and which tables a person may be shown.

``get_sql_table_guard()`` returns the guard the running build installs (see
``app.edition_services.sql_table_guard``). ``SqlTableGuard`` is the default: it allows every table and
changes nothing, so the SQL tool behaves exactly as it did without a guard. A build that limits who may
read which table overrides what it limits.

Imports stay lazy: ``app.edition_services`` is imported early.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = ["NoteSources", "ParsedQuery", "SqlTableGuard", "TableName", "fold_name", "default_sql_table_guard", "get_sql_table_guard"]


def fold_name(name: str, *, quoted: bool, source_type: str) -> str | None:
    """A name as the database compares it. PostgreSQL folds an unquoted name to lower case and Snowflake to upper case
    (ASCII letters only: a multibyte encoding folds no others), and both compare a quoted name exactly. MariaDB compares
    names as they are written (``lower_case_table_names`` can make the server read more of them as one: a reference
    that only the server's folding would match is then not admitted). Never ``str.lower``: it folds more than the
    database does (Kelvin sign, dotted capital I). ``None`` for an unquoted name with a non-ASCII letter."""
    if quoted or source_type == "mariadb":
        return name
    if not name.isascii():
        return None
    return name.upper() if source_type == "snowflake" else name.lower()


@dataclass(frozen=True)
class TableName:
    """A table as a query names it: ``catalog.schema.name``, the first two as written or ``None``. The ``*_quoted``
    flags say which parts were written quoted (``resolved`` needs them: a quoted name keeps its case)."""

    name: str
    schema: str | None = None
    catalog: str | None = None
    name_quoted: bool = False
    schema_quoted: bool = False
    catalog_quoted: bool = False

    def resolved(self, source_type: str) -> tuple[str, str | None, str | None] | None:
        """``(name, schema, catalog)`` as the database of ``source_type`` compares them, or ``None`` when a part cannot
        be resolved (the caller must then not treat the reference as any table)."""
        name = fold_name(self.name, quoted=self.name_quoted, source_type=source_type)
        schema = None if self.schema is None else fold_name(self.schema, quoted=self.schema_quoted, source_type=source_type)
        catalog = None if self.catalog is None else fold_name(self.catalog, quoted=self.catalog_quoted, source_type=source_type)
        if name is None or (self.schema is not None and schema is None) or (self.catalog is not None and catalog is None):
            return None
        return name, schema, catalog


@dataclass(frozen=True)
class ParsedQuery:
    """What a query reads. ``tables`` are the real tables (a name that refers to a ``WITH`` query is not one).
    ``functions`` lists what the table list cannot vouch for: a function that is not on the allow-list of plain
    functions (``ts_stat``, ``query_to_xml``, ``dblink``, a user-defined one...), a table function that is not plain,
    and a table of a system schema. A guard that limits tables refuses the query when it is not empty."""

    tables: tuple[TableName, ...] = ()
    functions: tuple[str, ...] = ()


@dataclass(frozen=True)
class NoteSources:
    """The tables of one connector whose content may be used to write what is shown to everyone who may see one of
    its tables: their record ids, and the ``virtualRecordId`` their indexed content carries. Empty: none."""

    record_ids: frozenset[str] = frozenset()
    virtual_record_ids: frozenset[str] = frozenset()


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
        query: str,
        source_type: str,
    ) -> str | None:
        """A refusal the caller may be shown, or ``None`` to run the query. ``query`` is the text that will run and
        ``source_type`` the dialect the caller named: a guard that limits tables takes the dialect from the connector
        itself (the caller's word is not trusted), parses with ``app.utils.sql_tables.parse_query_tables`` and refuses
        what it cannot resolve. Default: run it."""
        return None

    async def limits_tables(
        self,
        *,
        graph_provider: IGraphDBProvider | None,
        org_id: str,
        user_id: str,
        connector_id: str,
    ) -> bool:
        """Whether this connector limits which tables a person may read. A connector with no limits runs every query
        as before; one with limits also has the functions and operators its queries call checked, and its database
        errors kept from the person. A guard that cannot tell answers ``True``. Default: no limits."""
        return False

    async def qualify_tables(
        self,
        *,
        graph_provider: IGraphDBProvider | None,
        org_id: str,
        user_id: str,
        connector_id: str,
        query: str,
    ) -> str | None:
        """``query`` with the schema written in front of every table it names without one, for a connector whose queries
        run with no schema on the search path; ``None`` when a table cannot be placed in exactly one schema. Default:
        the text as it is."""
        return query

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

    async def note_sources(
        self,
        *,
        graph_provider: IGraphDBProvider | None,
        org_id: str,
        connector_id: str,
        table_id: str,
    ) -> NoteSources | None:
        """The tables of ``connector_id`` whose content may be used to write the notes of ``table_id``. The notes are
        shown to everyone who may see that table, so a guard that limits tables names only the tables all of those
        people may see too, and none when it cannot tell. ``None``: every table of the connector. Default: ``None``."""
        return None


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
    """Run the installed guard on ``query``. A refusal, or ``None`` to run it. A guard that does not look at queries
    is not called, so the default costs nothing."""
    guard = guard or get_sql_table_guard()
    if not guard.active:
        return None
    return await guard.check(
        graph_provider=graph_provider, org_id=org_id, user_id=user_id, connector_id=connector_id,
        query=query, source_type=source_type,
    )
