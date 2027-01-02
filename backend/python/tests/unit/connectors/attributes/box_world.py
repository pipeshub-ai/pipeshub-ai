"""A small Box enterprise for the attribute adapter tests: its metadata templates and the values a listing gives its
items, with the messy cases a real enterprise has.

- every field type a template takes, a deprecated ``integer`` field among them, and a taxonomy that selects several;
- one display name on two templates (``Region`` on ``contract`` and ``invoice``);
- a hidden template (kept for API use) and a classification template, which is no attribute;
- a field type that is no attribute (``unknownType``) and a field with no id;
- empty values: an item with no instance, an empty tag list, no shared link.

Every record is the form ``metadata_fields.item_values`` and ``template_values`` give: values by field id.
"""

from __future__ import annotations

import copy
from typing import Any

from app.connectors.sources.box.metadata_fields import (
    ITEM_READER,
    item_definitions,
    template_definitions,
)

SCOPE = "enterprise_4242"


def _template(key: str, fields: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"type": "metadata_template", "id": f"tpl-{key}", "scope": SCOPE, "templateKey": key, "displayName": key.title(),
            "hidden": False, "fields": fields, **extra}


TEMPLATES: list[dict[str, Any]] = [
    _template("contract", [
        {"id": "c-stage", "type": "enum", "key": "stage", "displayName": "Stage",
         "options": [{"id": "o1", "key": "Draft"}, {"id": "o2", "key": "Signed"}]},
        {"id": "c-region", "type": "multiSelect", "key": "region", "displayName": "Region",
         "options": [{"id": "o3", "key": "EMEA"}, {"id": "o4", "key": "APAC"}]},
        {"id": "c-amount", "type": "float", "key": "amount", "displayName": "Amount"},
        {"id": "c-count", "type": "integer", "key": "count", "displayName": "Count"},
        {"id": "c-signed", "type": "date", "key": "signedOn", "displayName": "Signed on"},
        {"id": "c-party", "type": "string", "key": "party", "displayName": "Party"},
        {"id": "c-topic", "type": "taxonomy", "key": "topic", "displayName": "Topic", "taxonomyKey": "topics",
         "optionsRules": {"multiSelect": True, "selectableLevels": [1]}},
        {"id": "c-odd", "type": "unknownType", "key": "odd", "displayName": "Odd"},
        {"type": "string", "key": "noid", "displayName": "No id"},
    ]),
    _template("invoice", [{"id": "i-region", "type": "string", "key": "region", "displayName": "Region"}], hidden=True),
    _template("securityClassification-6VMVochwUWo", [
        {"id": "s-key", "type": "enum", "key": "Box__Security__Classification__Key", "displayName": "Classification"}]),
]

DEFINITIONS: list[dict[str, Any]] = [*item_definitions(), *template_definitions(TEMPLATES)]

_ITEM_IDS = frozenset({"tags", "classification", "shared_link_access"})
_TEMPLATE_IDS = frozenset({"c-stage", "c-region", "c-amount", "c-count", "c-signed", "c-party", "c-topic", "i-region"})
ATTRIBUTE_IDS = _ITEM_IDS | _TEMPLATE_IDS

RECORDS: list[dict[str, Any]] = [
    {"tags": ["q3", "legal"], "classification": "Confidential", "shared_link_access": "company",
     "c-stage": "Signed", "c-region": ["EMEA", "APAC"], "c-amount": 1250.5, "c-count": 3, "c-signed": "2026-11-03",
     "c-party": "Example Works", "c-topic": ["node-1", "node-2"], "i-region": "North"},
    {"tags": [], "classification": None, "shared_link_access": None, "c-stage": None, "c-region": [], "c-amount": None,
     "c-count": None, "c-signed": None, "c-party": "", "c-topic": [], "i-region": None},
    {"tags": ["draft"], "shared_link_access": "open", "c-stage": "Draft"},
]

#: A template can be hidden from the web app, and the catalog names it to every reader: every template field is
#: restricted. The item fields Box shows to every reader of the item.
HIDDEN = {ITEM_READER: _TEMPLATE_IDS}


def renamed(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**d, "displayName": f"{d.get('displayName')} (renamed)"} if "_template" in d else d for d in definitions]


def _other(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1_000
    if isinstance(value, list):
        return [f"twin-{v}" for v in value] or ["twin"]
    if isinstance(value, str) and value[:4].isdigit():
        return "1999-12-31"
    return f"twin-{value}" if value else "twin"


def twin(world: tuple[list[dict[str, Any]], list[dict[str, Any]]],
         field_ids: frozenset[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    definitions, records = copy.deepcopy(world)
    for d in definitions:
        if d.get("id") in field_ids:
            d["displayName"] = f"Twin {d['key']} label"
            d["options"] = [{**o, "key": f"twin-{o['key']}"} for o in d.get("options") or ()]
    for i, record in enumerate(records):
        for fid in field_ids & set(record):
            if i == 0:
                del record[fid]
            else:
                record[fid] = _other(record[fid])
    return definitions, records
