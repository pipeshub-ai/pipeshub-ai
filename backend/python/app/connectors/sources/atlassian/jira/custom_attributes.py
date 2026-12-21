"""Jira custom fields as attribute catalog entries and record attribute values.

Jira's field list (``/rest/api/3/field``, ``/rest/api/2/field``) says each custom
field's id, name and type. A field becomes a catalog attribute when its values
can be filtered and counted: numbers, dates, single and multi selects, cascading
selects, labels-like string lists and short text. Long text belongs to text
search, and people to the person roles, so neither is an attribute.

Jira has no per-user field security (a field configuration hides a field for a
project, not for a person), so every attribute here is visible to whoever may
read the issue.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.modules.attributes.definition import Cardinality
from app.modules.record_index.catalog import (
    AttributeDefinition,
    AttributeType,
    InvalidAttribute,
    attribute_key,
)

#: Catalog attributes per Jira site: one catalog entry holds them all, so this bounds that one value. The catalog is
#: read only by a lookup by name, never listed, so a site's every filterable field fits well below it.
MAX_CATALOG_ATTRIBUTES_PER_CONNECTOR = 10_000
#: Custom fields an issue search asks for: each one is a field in every issue of every page. The first ones by field
#: id, so a field added later (a higher id) never pushes out one already kept.
MAX_FETCHED_ATTRIBUTES = 500

_SCALAR_TYPES: dict[str, AttributeType] = {
    "number": AttributeType.NUMBER,
    "date": AttributeType.DATE,
    "datetime": AttributeType.DATE,
    "string": AttributeType.KEYWORD,
    "option": AttributeType.KEYWORD,
    "option-with-child": AttributeType.KEYWORD,
}
_ARRAY_ITEMS: dict[str, AttributeType] = {"option": AttributeType.KEYWORD, "string": AttributeType.KEYWORD}
#: Custom types whose string values are long text or machinery, not values to filter on.
_SKIPPED_CUSTOM = frozenset({
    "com.atlassian.jira.plugin.system.customfieldtypes:textarea",
    "com.pyxis.greenhopper.jira:gh-lexo-rank",
    "com.pyxis.greenhopper.jira:gh-epic-color",
    "com.pyxis.greenhopper.jira:gh-sprint",
    "com.pyxis.greenhopper.jira:gh-epic-link",
})


def attribute_type(field_def: Mapping[str, Any]) -> AttributeType | None:
    schema = field_def.get("schema") or {}
    if not isinstance(schema, Mapping) or str(schema.get("custom") or "") in _SKIPPED_CUSTOM:
        return None
    kind = str(schema.get("type") or "")
    if kind == "array":
        return _ARRAY_ITEMS.get(str(schema.get("items") or ""))
    return _SCALAR_TYPES.get(kind)


def _is_array(field_def: Mapping[str, Any]) -> bool:
    schema = field_def.get("schema") or {}
    return isinstance(schema, Mapping) and str(schema.get("type") or "") == "array"


def _field_order(field_id: str) -> tuple[int, str]:
    """``customfield_10016`` by its number, so a site's fields keep one order whatever order /field returns them in."""
    _, _, number = field_id.rpartition("_")
    return (int(number), field_id) if number.isdigit() else (2**63, field_id)


def catalog_definitions(
    fields: Iterable[Mapping[str, Any]], *, connector_id: str, connector_name: str,
) -> tuple[list[AttributeDefinition], int]:
    """The catalog entries of a site's filterable custom fields, by field id, and how many were left out past
    ``MAX_CATALOG_ATTRIBUTES_PER_CONNECTOR``."""
    eligible = []
    for f in fields:
        if not isinstance(f, Mapping) or not f.get("custom"):
            continue
        attr_type = attribute_type(f)
        field_id, name = str(f.get("id") or ""), str(f.get("name") or f.get("untranslatedName") or "").strip()
        if attr_type is not None and field_id and name:
            eligible.append((field_id, name, attr_type, f))
    eligible.sort(key=lambda e: _field_order(e[0]))
    out: list[AttributeDefinition] = []
    left_out = 0
    for field_id, name, attr_type, f in eligible:
        if len(out) >= MAX_CATALOG_ATTRIBUTES_PER_CONNECTOR:
            left_out += 1
            continue
        try:
            out.append(AttributeDefinition(
                key=attribute_key(connector_id, field_id), label=name, type=attr_type,
                connector_name=connector_name, connector_id=connector_id,
                aliases=tuple(str(c) for c in f.get("clauseNames") or () if str(c) != field_id and "[" not in str(c)),
                # A multi select or a labels-like list holds several values: each is matched and grouped on its own.
                cardinality=Cardinality.MANY if _is_array(f) else Cardinality.ONE,
            ))
        except InvalidAttribute:
            continue
    return out, left_out


def fetched_definitions(definitions: Iterable[AttributeDefinition]) -> list[AttributeDefinition]:
    """The attributes an issue search asks Jira for: the first ``MAX_FETCHED_ATTRIBUTES`` by field id."""
    return sorted(definitions, key=lambda d: _field_order(d.field_id))[:MAX_FETCHED_ATTRIBUTES]


def _plain(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, Mapping):
        if "value" in value:
            child = value.get("child")
            child_value = child.get("value") if isinstance(child, Mapping) else None
            return f"{value['value']} / {child_value}" if child_value else value["value"]
        return value.get("name")
    return value


def issue_attributes(
    fields: Mapping[str, Any], definitions: Mapping[str, AttributeDefinition],
) -> dict[str, Any]:
    """An issue's values, by catalog key, for the fields ``definitions`` (by Jira field id) names.
    A field the issue leaves empty is left out."""
    out: dict[str, Any] = {}
    for field_id, definition in definitions.items():
        raw = fields.get(field_id)
        if raw is None or raw in ("", []):
            continue
        value = [_plain(v) for v in raw] if isinstance(raw, list) else _plain(raw)
        if isinstance(value, list):
            value = [v for v in value if v not in (None, "")]
            if not value:
                continue
        elif value in (None, ""):
            continue
        out[definition.key] = value
    return out
