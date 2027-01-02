"""A small Notion world for the attribute adapter: two data sources and their rows, in the shapes of
https://developers.notion.com/reference/data-source and https://developers.notion.com/reference/page-property-values.

What it holds on purpose: one property name on both data sources with other types, the title id ``title`` in both,
URL-encoded property ids, an option a row still holds after it left the schema, empty values of every type, people,
relation, verification, rollup and formula properties, a relation to a data source the walk did not list, and a
trashed data source.
"""

from __future__ import annotations

import copy
from typing import Any

from app.connectors.core.attributes.kit import field_ref
from app.connectors.sources.notion.property_attributes import (
    FULL_ACCESS,
    ROW_READER,
    property_definitions,
    property_id,
)

DS_TASKS = "11111111-1111-4111-8111-111111111111"
DS_DEALS = "22222222-2222-4222-8222-222222222222"
DS_TRASHED = "33333333-3333-4333-8333-333333333333"
#: A data source the token cannot read: a relation to it is not an attribute.
DS_UNLISTED = "44444444-4444-4444-8444-444444444444"


def _opt(option_id: str, name: str) -> dict[str, Any]:
    return {"id": option_id, "name": name, "color": "default", "description": None}


def _value_opt(option_id: str, name: str) -> dict[str, Any]:
    return {"id": option_id, "name": name, "color": "default"}


_TASKS_SCHEMA: dict[str, dict[str, Any]] = {
    "Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
    # The same name as a number on the other data source.
    "Stage": {"id": "St%3Ag", "name": "Stage", "type": "select",
              "select": {"options": [_opt("o-plan", "Plan"), _opt("o-build", "Build")]}},
    "Status": {"id": "s%5Ct", "name": "Status", "type": "status",
               "status": {"options": [_opt("st-todo", "Not started"), _opt("st-done", "Done")],
                          "groups": [{"id": "g1", "name": "To-do", "color": "gray", "option_ids": ["st-todo"]}]}},
    "Tags": {"id": "tg", "name": "Tags", "type": "multi_select",
             "multi_select": {"options": [_opt("t-web", "Web"), _opt("t-api", "API")]}},
    "Estimate": {"id": "es", "name": "Estimate", "type": "number", "number": {"format": "number"}},
    "Done": {"id": "dn", "name": "Done", "type": "checkbox", "checkbox": {}},
    "Due": {"id": "du", "name": "Due", "type": "date", "date": {}},
    "Link": {"id": "ln", "name": "Link", "type": "url", "url": {}},
    "Contact": {"id": "ct", "name": "Contact", "type": "email", "email": {}},
    "Phone": {"id": "ph", "name": "Phone", "type": "phone_number", "phone_number": {}},
    "Task ID": {"id": "id", "name": "Task ID", "type": "unique_id", "unique_id": {"prefix": "TSK"}},
    "Notes": {"id": "nt", "name": "Notes", "type": "rich_text", "rich_text": {}},
    "Owner": {"id": "ow", "name": "Owner", "type": "people", "people": {}},
    "Deal": {"id": "rl", "name": "Deal", "type": "relation",
             "relation": {"data_source_id": DS_DEALS, "database_id": None, "type": "single_property",
                          "single_property": {}}},
    "Vendor": {"id": "vn", "name": "Vendor", "type": "relation",
               "relation": {"data_source_id": DS_UNLISTED, "database_id": None, "type": "single_property",
                            "single_property": {}}},
    "Verified": {"id": "vf", "name": "Verified", "type": "verification", "verification": {}},
    "Deal count": {"id": "ru", "name": "Deal count", "type": "rollup",
                   "rollup": {"relation_property_id": "rl", "relation_property_name": "Deal",
                              "rollup_property_id": "title", "rollup_property_name": "Name", "function": "count"}},
    "Score": {"id": "fo", "name": "Score", "type": "formula", "formula": {"expression": "prop(\"Estimate\") * 10"}},
    "Created": {"id": "cr", "name": "Created", "type": "created_time", "created_time": {}},
    "Files": {"id": "fi", "name": "Files", "type": "files", "files": {}},
}

_DEALS_SCHEMA: dict[str, dict[str, Any]] = {
    "Deal name": {"id": "title", "name": "Deal name", "type": "title", "title": {}},
    "Stage": {"id": "St%3Ag", "name": "Stage", "type": "number", "number": {"format": "percent"}},
    "Deal ID": {"id": "id", "name": "Deal ID", "type": "unique_id", "unique_id": {"prefix": None}},
    "Closed": {"id": "cl", "name": "Closed", "type": "date", "date": {}},
}

DATA_SOURCES: list[dict[str, Any]] = [
    {"object": "data_source", "id": DS_TASKS, "in_trash": False, "properties": _TASKS_SCHEMA,
     "parent": {"type": "database_id", "database_id": "db-tasks"}},
    {"object": "data_source", "id": DS_DEALS, "in_trash": False, "properties": _DEALS_SCHEMA,
     "parent": {"type": "database_id", "database_id": "db-deals"}},
    {"object": "data_source", "id": DS_TRASHED, "in_trash": True,
     "properties": {"Gone": {"id": "go", "name": "Gone", "type": "number", "number": {}}}},
]


def _row(ds_id: str, schema: dict[str, dict[str, Any]], values: dict[str, Any]) -> dict[str, Any]:
    properties = {}
    for name, prop in schema.items():
        kind = prop["type"]
        properties[name] = {"id": prop["id"], "type": kind, kind: values.get(name, _EMPTY[kind])}
        if kind == "relation":
            properties[name]["has_more"] = False
    return {"object": "page", "id": f"row-{len(values)}-{ds_id[:4]}", "properties": properties,
            "parent": {"type": "data_source_id", "data_source_id": ds_id, "database_id": "db"}}


#: Each type's empty value as a page response gives it.
_EMPTY: dict[str, Any] = {
    "title": [], "rich_text": [], "select": None, "status": None, "multi_select": [], "number": None,
    "checkbox": False, "date": None, "url": None, "email": None, "phone_number": None,
    "unique_id": {"prefix": None, "number": None}, "people": [], "relation": [], "verification": None,
    "rollup": {"type": "number", "number": None, "function": "count"},
    "formula": {"type": "number", "number": None}, "created_time": "2026-01-02T03:04:00.000Z", "files": [],
}

ROWS: list[dict[str, Any]] = [
    _row(DS_TASKS, _TASKS_SCHEMA, {
        "Name": [{"type": "text", "plain_text": "Ship it"}],
        "Stage": _value_opt("o-build", "Build"),
        "Status": _value_opt("st-done", "Done"),
        "Tags": [_value_opt("t-web", "Web"), _value_opt("t-api", "API")],
        "Estimate": 5, "Done": True,
        "Due": {"start": "2026-03-01", "end": "2026-03-04", "time_zone": None},
        "Link": "https://example.com/a", "Contact": "someone@example.com", "Phone": "+1 555 0100",
        "Task ID": {"prefix": "TSK", "number": 7},
        "Notes": [{"type": "text", "plain_text": "long notes"}],
        "Owner": [{"object": "user", "id": "u-1"}],
        "Deal": [{"id": "row-deal"}],
        "Vendor": [{"id": "row-vendor"}],
        "Verified": {"state": "verified", "date": {"start": "2026-03-01T00:00:00.000Z", "end": None},
                     "verified_by": {"object": "user", "id": "u-1"}},
        "Deal count": {"type": "number", "number": 1, "function": "count"},
        "Score": {"type": "number", "number": 50},
    }),
    # An option removed from the schema that the row still holds, and a date with a time.
    _row(DS_TASKS, _TASKS_SCHEMA, {
        "Stage": _value_opt("o-removed", "Retired"),
        "Due": {"start": "2026-03-01T10:00:00.000+00:00", "end": None, "time_zone": None},
        "Task ID": {"prefix": "TSK", "number": 8},
    }),
    # Every value empty.
    _row(DS_TASKS, _TASKS_SCHEMA, {}),
    _row(DS_DEALS, _DEALS_SCHEMA, {"Stage": 0.4, "Deal ID": {"prefix": None, "number": 3},
                                   "Closed": {"start": "2026-02-01", "end": None, "time_zone": None}}),
    # A page that is not a row: no values at all.
    {"object": "page", "id": "plain-page", "parent": {"type": "page_id", "page_id": "p"},
     "properties": {"title": {"id": "title", "type": "title", "title": []}}},
]

DEFINITIONS = property_definitions(DATA_SOURCES)


def ref(ds_id: str, raw_id: str) -> str:
    return field_ref(ds_id, property_id(raw_id))


_ATTRIBUTE_PROPS = {
    DS_TASKS: ("St%3Ag", "s%5Ct", "tg", "es", "dn", "du", "ln", "ct", "ph", "id", "ow", "rl", "vf"),
    DS_DEALS: ("St%3Ag", "id", "cl"),
}
ATTRIBUTE_IDS = frozenset(ref(ds, pid) for ds, pids in _ATTRIBUTE_PROPS.items() for pid in pids)
HIDDEN = {FULL_ACCESS: frozenset(), ROW_READER: ATTRIBUTE_IDS}


def renamed(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**d, "name": f"{d['name']} (renamed)"} for d in definitions]


def _other(kind: str, value: Any) -> Any:  # noqa: ANN401
    if kind in ("select", "status"):
        return _value_opt("twin-option", "Twin")
    if kind == "multi_select":
        return [_value_opt("twin-option", "Twin")]
    if kind == "number":
        return 1_000
    if kind == "checkbox":
        return not value
    if kind == "date":
        return {"start": "1999-12-31", "end": None, "time_zone": None}
    if kind == "unique_id":
        return {"prefix": "TWN", "number": 99}
    if kind == "people":
        return [{"object": "user", "id": "twin-user"}]
    if kind == "relation":
        return [{"id": "twin-page"}]
    if kind == "verification":
        return {"state": "expired", "date": None, "verified_by": None}
    return "twin-value"


def twin(world: tuple[list[dict[str, Any]], list[dict[str, Any]]],
         field_ids: frozenset[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    definitions, records = copy.deepcopy(world)
    for d in definitions:
        if ref(d["data_source_id"], d["id"]) in field_ids:
            d["name"] = f"Twin {d['name']}"
            config = d.get(d["type"])
            if isinstance(config, dict) and "options" in config:
                config["options"] = [{**o, "id": f"twin-{o['id']}", "name": f"Twin {o['name']}"}
                                     for o in config["options"]]
    for i, record in enumerate(records):
        ds = (record.get("parent") or {}).get("data_source_id")
        for prop in (record.get("properties") or {}).values():
            if not ds or ref(ds, prop["id"]) not in field_ids:
                continue
            kind = prop["type"]
            prop[kind] = _EMPTY[kind] if i == 0 else _other(kind, prop[kind])
    return definitions, records
