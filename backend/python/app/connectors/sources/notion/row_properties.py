"""The property values of a database row, for the row's own page in per-user mode.

There a database's table keeps only its columns, and each row is a page with its own grant. So the
row's page is where its values are read.

Shown: values stored on the page itself. Columns that refer to other pages or people aren't shown
yet, and neither are calculated columns, files or column types this module does not know.
"""
from __future__ import annotations

import copy
import re
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.connectors.sources.notion.block_parser import NotionBlockParser

_TEXT_TYPES = frozenset({"title", "rich_text"})
_SHOWN_TYPES = _TEXT_TYPES | {
    "number", "select", "multi_select", "status", "date", "checkbox", "url", "email", "phone_number",
    "created_time", "last_edited_time", "unique_id",
}
_NO_VALUE_TYPES = frozenset({"button"})
# Rich text the author typed, the only kind of item shown.
_TYPED_TEXT = frozenset({"text", "equation"})
# A link to a page in Notion: a value holding one is a reference to another page, not shown yet.
_NOTION_ADDRESS = re.compile(r"notion\.(?:so|site|com)\b|notion://", re.IGNORECASE)

# Raise when what a row or a table says changes: every stored one is then read again.
ROW_FORMAT = "1"
_MARK_PREFIX = "view:"

TABLE_NOTE = (
    "This table lists only its column names. Each row is a separate page inside this database that shows "
    "its own values: search for a row by its name, or open the pages under this database."
)


def with_row_mark(revision: str | None, mark: str | None) -> str | None:
    """``revision`` carrying ``mark``, its other parts kept: a record stored without it is read once more."""
    if not revision or not mark:
        return revision
    edited, *rest = revision.split("|")
    return "|".join([edited, f"{_MARK_PREFIX}{mark}", *(p for p in rest if not p.startswith(_MARK_PREFIX))])


def row_mark_of(revision: str | None) -> str | None:
    return next((p.removeprefix(_MARK_PREFIX) for p in (revision or "").split("|")[1:]
                 if p.startswith(_MARK_PREFIX)), None)


def is_row(page: dict[str, Any]) -> bool:
    return (page.get("parent") or {}).get("type") in ("data_source_id", "database_id")


def shown_columns(properties: dict[str, Any]) -> dict[str, Any]:
    """The properties, or columns of a data source, of the kinds that are shown."""
    return {
        name: prop for name, prop in properties.items()
        if isinstance(prop, dict) and prop.get("type") in _SHOWN_TYPES
    }


def _flat(text: str) -> str:
    """On one line, so that nothing in a name or a value reads as a line of its own."""
    return " ".join(text.splitlines())


def _is_stored_value(prop: dict[str, Any]) -> bool:
    kind = prop.get("type", "")
    value = prop.get(kind)
    if kind in _TEXT_TYPES:
        return all(
            isinstance(item, dict) and item.get("type") in _TYPED_TEXT
            and not _NOTION_ADDRESS.search(" ".join((
                str(item.get("plain_text") or ""), str(item.get("href") or ""),
                str(((item.get("text") or {}).get("link") or {}).get("url") or ""),
            )))
            for item in value or []
        )
    return not (isinstance(value, str) and _NOTION_ADDRESS.search(value))


def _value(prop: dict[str, Any], parser: NotionBlockParser) -> str:
    kind = prop.get("type")
    number = prop.get("number")
    if kind == "number" and isinstance(number, float):
        return format(Decimal(repr(number)), "f")  # 0.00001, not 1e-05
    value = parser._extract_property_value(prop) or ""  # Notion sends null for a date or option it has none of
    zone = (prop.get("date") or {}).get("time_zone") if kind == "date" else None
    return f"{value} ({zone})" if zone and value else value


async def render_row_properties(
    page_id: str,
    properties: dict[str, Any],
    columns: list[tuple[str, str]],
    parser: NotionBlockParser,
    *,
    fetch_items: Callable[[str, str], Awaitable[dict[str, Any] | None]],
) -> str | None:
    """One ``name: value`` line per shown property in the database's column order, then one line saying
    that there are other columns. ``columns``: (name, type) of the data source; empty keeps the page
    object's order."""
    shown = copy.deepcopy(shown_columns(properties))
    cut = await parser.expand_truncated_properties([{"id": page_id, "properties": shown}], fetch_items)
    order = [name for name, _ in columns if name in properties]
    order += [name for name in properties if name not in order]

    lines: list[str] = []
    # A column this reader was not told about counts too. Only shown columns are named.
    left_out = any(name not in properties and kind not in _NO_VALUE_TYPES for name, kind in columns)
    for name in order:
        prop = shown.get(name)
        # A value left cut is not shown: what follows may be a mention or a link to another page.
        if prop is None or (page_id, prop.get("id")) in cut or not _is_stored_value(prop):
            left_out = left_out or (properties[name] or {}).get("type") not in _NO_VALUE_TYPES
            continue
        value = _value(prop, parser)
        value = _flat(value) if value.strip() else "(empty)"
        lines.append(f"{_flat(name)}: {value}")
    if left_out:
        lines.append("Some columns are not shown here; open the page in Notion to see them.")
    return "\n".join(lines) or None
