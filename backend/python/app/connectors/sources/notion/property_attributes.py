"""Notion data source properties as attribute catalog entries and record attribute values.

A data source's schema (``properties`` on a data source object, https://developers.notion.com/reference/data-source)
names each property's id, name and type. Property ids repeat across data sources (the title is ``title`` in every
one), so a key is ``<connector id>/<data source id>:<property id>``. A property keeps its id when it is renamed
(https://developers.notion.com/reference/property-object), and so does its key.

Which types are attributes (https://developers.notion.com/reference/page-property-values):

- select, status, multi_select: enums; the option id is stored, since it too survives a rename;
- number, checkbox, date (its start), url, email, phone_number, unique_id: one value each.

Left out:

- title and rich_text: text, searched, never a filter; the title is already the record's name;
- people, created_by, last_edited_by: no person role fits a property the database owner names, and a page response
  can omit people past 25, so a value read from it may be cut;
- relation: a page response holds at most 25 related pages; the rest cost a request per page;
- formula, rollup: their result type is not in the schema, and Notion computes them from references a page response
  may not hold in full;
- created_time, last_edited_time: already the record's own times;
- files, button, verification, place: not values to filter on.

Who sees a value: Notion lets a database's owner hide a property, or its values, from chosen people
(https://www.notion.com/help/database-property-access), and the API does not say which rules a database has. People
with full access to the database always see every property. The properties Notion never restricts are open to every
reader of the row; of those, only ``unique_id`` is an attribute here. Every other attribute is restricted to readers
with full access, and served to nobody until a grant for that audience exists.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from app.connectors.core.attributes.kit import (
    AttributeKit,
    DefinitionsUnreadable,
    field_ref,
)
from app.connectors.core.attributes.source import AttributeSource, FieldSpec
from app.connectors.sources.notion.declaration import NOTION_DECLARATION
from app.modules.attributes.definition import AttributeType, Cardinality
from app.modules.attributes.keys import InvalidKey

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.connectors.core.interfaces.connector.declaration import (
        ConnectorDeclaration,
    )

#: Readers with full access to the database: Notion never hides a property from them.
FULL_ACCESS = "full_access"
#: Any other reader of a row.
ROW_READER = "row_reader"

_TYPES: dict[str, tuple[AttributeType, Cardinality]] = {
    "select": (AttributeType.ENUM, Cardinality.ONE),
    "status": (AttributeType.ENUM, Cardinality.ONE),
    "multi_select": (AttributeType.ENUM, Cardinality.MANY),
    "number": (AttributeType.NUMBER, Cardinality.ONE),
    "checkbox": (AttributeType.BOOL, Cardinality.ONE),
    "date": (AttributeType.DATE, Cardinality.ONE),
    "url": (AttributeType.KEYWORD, Cardinality.ONE),
    "email": (AttributeType.KEYWORD, Cardinality.ONE),
    "phone_number": (AttributeType.KEYWORD, Cardinality.ONE),
    "unique_id": (AttributeType.KEYWORD, Cardinality.ONE),
}
#: Attribute types no property access rule can hide (https://www.notion.com/help/database-property-access).
_NEVER_RESTRICTED = frozenset({"unique_id"})


def property_id(raw: object) -> str:
    """A property id as the key holds it: Notion answers it URL-encoded (``%3AUPp``), decoded once here."""
    return unquote(raw) if isinstance(raw, str) else ""


def row_data_source(page: Mapping[str, Any]) -> str:
    """The data source a row belongs to; empty for a page that is not a row of one."""
    parent = page.get("parent") or {}
    if not isinstance(parent, dict) or parent.get("type") != "data_source_id":
        return ""
    return str(parent.get("data_source_id") or "")


class MalformedSchema(DefinitionsUnreadable):
    """A live data source without an id, or without a schema of property objects. Notion's data source object always
    holds ``properties`` ("Data source results always include their full property schema",
    https://developers.notion.com/reference/post-search), so this is an unreadable answer, not an empty schema: read as
    one, the save would drop the data source's attributes from the catalog."""

    def __init__(self, malformed: int) -> None:
        super().__init__(f"{malformed} data source schema(s) unreadable")
        self.malformed = malformed


def property_definitions(data_sources: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One definitions item per property of each live data source, carrying the data source's id. A trashed data source
    adds none; one whose id or schema is unreadable refuses the whole pass (``MalformedSchema``)."""
    out: list[dict[str, Any]] = []
    malformed = 0
    for ds in data_sources:
        if ds.get("in_trash") or ds.get("archived"):
            continue
        ds_id = ds.get("id")
        properties = ds.get("properties")
        if not ds_id or not isinstance(properties, dict) or not all(isinstance(p, dict) for p in properties.values()):
            malformed += 1
            continue
        out.extend({**prop, "data_source_id": ds_id} for prop in properties.values())
    if malformed:
        raise MalformedSchema(malformed)
    return out


class NotionAttributeSource(AttributeSource):
    log_name = "notion"
    record_audiences = frozenset({FULL_ACCESS, ROW_READER})
    field_ids_per_kind = True

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        """``raw`` is an item of ``property_definitions``."""
        kind = str(raw.get("type") or "")
        mapped = _TYPES.get(kind)
        ds_id, prop_id = str(raw.get("data_source_id") or ""), property_id(raw.get("id"))
        if mapped is None or not ds_id or not prop_id:
            return None
        config = raw.get(kind) if isinstance(raw.get(kind), dict) else {}
        options = config.get("options") if mapped[0] is AttributeType.ENUM else None
        return FieldSpec(
            field_id=prop_id, label=str(raw.get("name") or "").strip(), type=mapped[0], cardinality=mapped[1],
            audiences=self.record_audiences if kind in _NEVER_RESTRICTED else frozenset({FULL_ACCESS}),
            enum_values=tuple((str(o["id"]), str(o.get("name") or o["id"]))
                              for o in options or () if isinstance(o, dict) and o.get("id")),
            kind=ds_id,
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        if isinstance(raw, dict):
            if "start" in raw:
                return raw.get("start")
            if "number" in raw and "prefix" in raw:
                number, prefix = raw.get("number"), raw.get("prefix")
                if number is None:
                    return None
                return f"{prefix}-{number}" if prefix else str(number)
            return raw.get("id")
        if isinstance(raw, (bool, int, float, str)):
            return raw
        return None

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        """A row's values by ``field_ref``, from the page object the search or query already returned."""
        ds_id = row_data_source(record)
        properties = record.get("properties")
        if not ds_id or not isinstance(properties, dict):
            return {}
        out: dict[str, Any] = {}
        for prop in properties.values():
            if not isinstance(prop, dict) or prop.get("type") not in _TYPES or not (pid := property_id(prop.get("id"))):
                continue
            try:
                out[field_ref(ds_id, pid)] = prop.get(prop["type"])
            except InvalidKey:
                continue
        return out

    def declaration(self) -> ConnectorDeclaration:
        return NOTION_DECLARATION


SOURCE = NotionAttributeSource()


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)
