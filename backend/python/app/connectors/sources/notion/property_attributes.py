"""Notion data source properties as attribute catalog entries and record attribute values.

A data source's schema (``properties`` on a data source object, https://developers.notion.com/reference/data-source)
names each property's id, name and type. Property ids repeat across data sources (the title is ``title`` in every
one), so a key is ``<connector id>/<data source id>:<property id>``. A property keeps its id when it is renamed
(https://developers.notion.com/reference/property-object), and so does its key.

Which types are attributes (https://developers.notion.com/reference/page-property-values):

- select, status, multi_select: enums; the option id is stored, since it too survives a rename;
- number, checkbox, date (its start), url, email, phone_number, unique_id: one value each;
- verification: an enum of its three documented states (``verified``, ``unverified``, ``expired``); its schema lists no
  options (https://developers.notion.com/reference/property-object);
- people: the accounts it names, as PERSON values (``u:<Notion user id>``, the id the user sync and the record's
  creator and editor carry). A page response's limit reads "More than 25 people may be omitted." and the response
  says nothing when it did, so a list of 25 or more reads as cut; a group in the list reads as a group, since no
  stored form holds one;
- relation: the pages it names, as REFERENCE values (``x:<page id>``, the related row's own external id). A page
  response holds at most 25 and says ``has_more`` when there are more: such a value reads as cut. A relation whose
  related data source the walk did not list is left out: "Missing access can leave relation values empty or make
  formula and rollup results incomplete.", so an empty list from it proves nothing.

Left out:

- title and rich_text: text, searched, never a filter; the title is already the record's name;
- created_by, last_edited_by: the record's own creator and editor, already stored as its people;
- formula, rollup: their result type is not in the schema (a formula's schema "contains an ``expression`` string"
  and nothing more; https://developers.notion.com/reference/property-object), so no key can be typed before the rows
  are read, and Notion computes them from references a page response may not hold in full;
- created_time, last_edited_time: already the record's own times;
- files, button, place: not values to filter on.

Who sees a value: Notion lets a database's owner hide a property, or its values, from chosen people
(https://www.notion.com/help/database-property-access), and the API does not say which rules a database has. People
with full access to the database always see every property. Every attribute here, the ID too (a type Notion's help says
no rule can hide), is restricted to readers with full access and served to nobody until a grant for that audience
exists: one rule for every key until a grant says otherwise.

A value read as unknown, never as empty (the unreadable marker): a property of the row's data source the page does not
list (a row page lists every property of its data source, empty ones too, so a missing one was not read), a property
without its value field, one whose type is no longer an attribute, and a value in a shape Notion does not document (an
option without its id, a date without its start).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from app.connectors.core.attributes.kit import (
    AttributeKit,
    DefinitionsUnreadable,
    field_ref,
)
from app.connectors.core.attributes.source import (
    AttributeSource,
    FieldSpec,
    Unreadable,
)
from app.connectors.sources.notion.declaration import NOTION_DECLARATION
from app.modules.attributes import source_refs
from app.modules.attributes.definition import AttributeType, Cardinality
from app.modules.attributes.keys import PART_SEPARATOR, InvalidKey, encode_part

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
    "verification": (AttributeType.ENUM, Cardinality.ONE),
    "people": (AttributeType.PERSON, Cardinality.MANY),
    "relation": (AttributeType.REFERENCE, Cardinality.MANY),
}
#: The states a verification value holds; Notion documents no others and the schema lists none.
VERIFICATION_STATES: tuple[tuple[str, str], ...] = (
    ("verified", "Verified"), ("unverified", "Unverified"), ("expired", "Expired"))
#: The most people or related pages a page response lists for one property; past it the rest are not in the response.
PAGE_REFERENCE_CAP = 25
#: Set by ``property_definitions`` on a relation whose related data source the walk listed.
RELATION_TARGET_LISTED = "relation_target_listed"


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
    live: list[tuple[str, dict[str, Any]]] = []
    malformed = 0
    for ds in data_sources:
        if ds.get("in_trash") or ds.get("archived"):
            continue
        ds_id = ds.get("id")
        properties = ds.get("properties")
        if not ds_id or not isinstance(properties, dict) or not all(isinstance(p, dict) for p in properties.values()):
            malformed += 1
            continue
        live.append((str(ds_id), properties))
    if malformed:
        raise MalformedSchema(malformed)
    listed = {ds_id for ds_id, _ in live}
    out: list[dict[str, Any]] = []
    for ds_id, properties in live:
        for prop in properties.values():
            item = {**prop, "data_source_id": ds_id}
            if prop.get("type") == "relation":
                config = prop.get("relation") if isinstance(prop.get("relation"), dict) else {}
                item[RELATION_TARGET_LISTED] = str(config.get("data_source_id") or "") in listed
            out.append(item)
    return out


def _people(value: object) -> Any:  # noqa: ANN401
    if not isinstance(value, list):
        return Unreadable.READ_FAILED
    if len(value) >= PAGE_REFERENCE_CAP:
        return Unreadable.CUT
    out: list[str] = []
    for item in value:
        if isinstance(item, dict) and item.get("object") == "group":
            return Unreadable.GROUP
        if not isinstance(item, dict) or item.get("object") != "user" or not isinstance(item.get("id"), str):
            return Unreadable.READ_FAILED
        try:
            out.append(source_refs.account(item.get("id")))
        except source_refs.InvalidRef:
            return Unreadable.READ_FAILED
    return out


def _relation(prop: Mapping[str, Any]) -> Any:  # noqa: ANN401
    value = prop.get("relation")
    if not isinstance(value, list):
        return Unreadable.READ_FAILED
    # ``has_more`` is documented on a relation value; without it a full list may still be cut.
    if prop.get("has_more") or ("has_more" not in prop and len(value) >= PAGE_REFERENCE_CAP):
        return Unreadable.CUT
    out: list[str] = []
    for item in value:
        page_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(page_id, str):
            # ``record`` stringifies what it is given: a list id would be stored as a page id no row has.
            return Unreadable.READ_FAILED
        try:
            out.append(source_refs.record(page_id))
        except source_refs.InvalidRef:
            return Unreadable.READ_FAILED
    return out


def _verification(value: object) -> Any:  # noqa: ANN401
    if value is None:
        return None
    state = value.get("state") if isinstance(value, dict) else None
    # Checked as a string first: an unhashable state (a list, an object) would raise in the lookup and fail the walk.
    return state if isinstance(state, str) and state in dict(VERIFICATION_STATES) else Unreadable.READ_FAILED


_FROM_PROPERTY = {
    "people": lambda prop: _people(prop.get("people")),
    "relation": _relation,
    "verification": lambda prop: _verification(prop.get("verification")),
}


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
        if kind == "relation" and raw.get(RELATION_TARGET_LISTED) is not True:
            return None
        config = raw.get(kind) if isinstance(raw.get(kind), dict) else {}
        options = config.get("options") if mapped[0] is AttributeType.ENUM else None
        enum_values = VERIFICATION_STATES if kind == "verification" else tuple(
            (str(o["id"]), str(o.get("name") or o["id"])) for o in options or () if isinstance(o, dict) and o.get("id"))
        return FieldSpec(
            field_id=prop_id, label=str(raw.get("name") or "").strip(), type=mapped[0], cardinality=mapped[1],
            audiences=frozenset({FULL_ACCESS}), enum_values=enum_values, kind=ds_id,
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        if isinstance(raw, dict):
            if "start" in raw:
                # Notion documents ``start`` as required on a date value.
                start = raw.get("start")
                return start if isinstance(start, str) and start else Unreadable.READ_FAILED
            if "number" in raw and "prefix" in raw:
                number, prefix = raw.get("number"), raw.get("prefix")
                if number is None:
                    return None
                return f"{prefix}-{number}" if prefix else str(number)
            option = raw.get("id")
            return option if isinstance(option, str) and option else Unreadable.READ_FAILED
        if isinstance(raw, (bool, int, float, str)):
            return raw
        return Unreadable.READ_FAILED

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        """A row's values by ``field_ref``, from the page object the search or query already returned. A property whose
        value field is missing, or whose type is not an attribute (it changed since the definitions were read), is
        unreadable under its key."""
        ds_id = row_data_source(record)
        properties = record.get("properties")
        if not ds_id or not isinstance(properties, dict):
            return {}
        out: dict[str, Any] = {}
        for prop in properties.values():
            if not isinstance(prop, dict) or not (pid := property_id(prop.get("id"))):
                continue
            kind = prop.get("type")
            try:
                ref = field_ref(ds_id, pid)
            except InvalidKey:
                continue
            if kind not in _TYPES or kind not in prop:
                out[ref] = Unreadable.READ_FAILED
            else:
                out[ref] = _FROM_PROPERTY[kind](prop) if kind in _FROM_PROPERTY else prop[kind]
        return out

    def unlisted_field(self, record: Mapping[str, Any], field_ref: str) -> Unreadable | None:
        """A property of the row's own data source that the page does not list was not read; one of another data
        source is simply not this row's."""
        ds_id = row_data_source(record)
        if not ds_id or not isinstance(record.get("properties"), dict):
            return None
        try:
            mine = field_ref.partition(PART_SEPARATOR)[0] == encode_part(ds_id)
        except InvalidKey:
            return None
        return Unreadable.READ_FAILED if mine else None

    def declaration(self) -> ConnectorDeclaration:
        return NOTION_DECLARATION


SOURCE = NotionAttributeSource()


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)
