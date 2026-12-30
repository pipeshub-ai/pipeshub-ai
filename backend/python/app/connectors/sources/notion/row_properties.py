"""The values of a database row, for the row's own page in per-user mode.

There one stored copy of a page is shown to everyone who can open it, so it holds only what each of
them has: the columns whose access Notion does not let a database owner restrict by person
(https://www.notion.com/help/database-property-access). The line saying that other columns are not
shown is on every row, whatever the reader was given. A database's table names the same columns only.
"""
from __future__ import annotations

import copy
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.connectors.sources.notion.block_parser import NotionBlockParser

# In the order they are shown. Columns that name people can't be restricted either, but aren't shown yet.
_SHOWN_TYPES = ("title", "unique_id", "created_time", "last_edited_time")
# Rich text the author typed, the only kind of item shown in a title.
_TYPED_TEXT = frozenset({"text", "equation"})
# A link to a page in Notion: a title holding one is a reference to another page, not shown yet.
_NOTION_ADDRESS = re.compile(r"notion\.(?:so|site|com)\b|notion://", re.IGNORECASE)

# Raise when what a row or a table says changes: every stored one is then read again.
ROW_FORMAT = "3"
# The same for a page that is not a row.
PAGE_FORMAT = "page1"
_MARK_PREFIX = "view:"

_ROW_NOTE = "Other columns of this database are not shown here; open the page in Notion to see them."
TABLE_NOTE = (
    "This table may not list every column of the database. Each row is a separate page inside this "
    "database: search for a row by its name, or open the pages under this database."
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


OTHER_PAGE = "another page"
_CHILD_LABELS = {"child_page": "Sub-page", "child_database": "Database"}
_PAGE_MENTIONS = ("page", "database", "data_source")
_LINK_MENTIONS = ("link_mention", "link_preview")


def hide_page_references[T](node: T) -> T:
    """Take the titles of other pages and databases out of Notion JSON, in place.

    Notion fills them in for whoever's token read it, and may give one reader a title another cannot see.
    """
    if isinstance(node, list):
        for item in node:
            hide_page_references(item)
    elif isinstance(node, dict):
        kind = node.get("type")
        if kind == "mention" and isinstance(mention := node.get("mention"), dict):
            _hide_mention(node, mention)
        elif isinstance(kind, str) and kind in _CHILD_LABELS and isinstance(child := node.get(kind), dict) and "title" in child:
            child["title"] = _CHILD_LABELS[kind]
        for value in node.values():
            hide_page_references(value)
    return node


def _hide_mention(item: dict[str, Any], mention: dict[str, Any]) -> None:
    kind = mention.get("type")
    if kind in _LINK_MENTIONS:
        link = mention.get(kind) or {}
        if not any(_NOTION_ADDRESS.search(str(a or "")) for a in (link.get("href"), link.get("url"), item.get("href"))):
            return
        mention[kind] = {}
    elif kind not in _PAGE_MENTIONS:
        return
    item["plain_text"] = OTHER_PAGE
    item["href"] = None  # the address can spell the title


def is_row(page: dict[str, Any]) -> bool:
    return (page.get("parent") or {}).get("type") in ("data_source_id", "database_id")


def shown_columns(properties: dict[str, Any]) -> dict[str, Any]:
    """The properties, or columns of a data source, that are shown, in one order for every reader."""
    shown = [
        (name, prop) for name, prop in properties.items()
        if isinstance(prop, dict) and prop.get("type") in _SHOWN_TYPES
    ]
    return dict(sorted(shown, key=lambda item: (_SHOWN_TYPES.index(item[1]["type"]), item[0])))


def _flat(text: str) -> str:
    """On one line, so that nothing in a name or a value reads as a line of its own."""
    return " ".join(text.splitlines())


def _is_stored_value(prop: dict[str, Any]) -> bool:
    if prop.get("type") != "title":
        return True
    items = prop.get("title") or []
    if not all(isinstance(item, dict) and item.get("type") in _TYPED_TEXT for item in items):
        return False
    addresses = [
        "".join(str(item.get("plain_text") or "") for item in items),  # an address may span two items
        *(str(item.get("href") or "") for item in items),
        *(str(((item.get("text") or {}).get("link") or {}).get("url") or "") for item in items),
    ]
    return not any(_NOTION_ADDRESS.search(text) for text in addresses)


async def render_row_properties(
    page_id: str,
    properties: dict[str, Any],
    parser: NotionBlockParser,
    *,
    fetch_items: Callable[[str, str], Awaitable[dict[str, Any] | None]],
) -> str:
    """One ``name: value`` line per shown column, then the line saying that others are not shown."""
    shown = copy.deepcopy(shown_columns(properties))
    cut = await parser.expand_truncated_properties([{"id": page_id, "properties": shown}], fetch_items)
    lines: list[str] = []
    for name, prop in shown.items():
        # A title left cut is not shown: what follows may be a mention or a link to another page.
        if (page_id, prop.get("id")) in cut or not _is_stored_value(prop):
            continue
        value = parser._extract_property_value(prop) or ""
        lines.append(f"{_flat(name)}: {_flat(value) if value.strip() else '(empty)'}")
    return "\n".join([*lines, _ROW_NOTE])
