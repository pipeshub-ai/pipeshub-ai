"""Jira custom fields as attribute catalog entries and record attribute values.

Jira's field list (``/rest/api/3/field``, ``/rest/api/2/field``) says each custom
field's id, name and type. A field becomes a catalog attribute when its values
can be filtered and counted: numbers, dates, single and multi selects, cascading
selects, labels-like string lists and short text. Long text belongs to text
search, and people to the person roles, so neither is an attribute.

Jira has no per-user field security (a field configuration hides a field for a
project, not for a person), so every attribute here is visible to whoever may
read the issue.

``JiraAttributeSource`` is Jira's adapter for the shared kit
(``app.connectors.core.attributes``); the functions below keep the names the
connector and its callers use.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.connectors.core.attributes import kit as attribute_kit
from app.connectors.core.attributes.kit import AttributeKit
from app.connectors.core.attributes.source import AttributeSource, FieldSpec, Unreadable
from app.modules.attributes.definition import Cardinality
from app.modules.record_index.catalog import (
    AttributeDefinition,
    AttributeType,
)

#: Catalog attributes per Jira site: one catalog entry holds them all, so this bounds that one value. The catalog is
#: read only by a lookup by name, never listed, so a site's every filterable field fits well below it.
MAX_CATALOG_ATTRIBUTES_PER_CONNECTOR = attribute_kit.MAX_DEFINITIONS_PER_CONNECTOR
#: Custom fields an issue search asks for: each one is a field in every issue of every page. The first ones by field
#: id, so a field added later (a higher id) never pushes out one already kept.
MAX_FETCHED_ATTRIBUTES = attribute_kit.MAX_FETCHED_FIELDS

#: Whoever may read an issue: Jira shows a field to every reader of the issue or to none of them.
ISSUE_READER = "issue_reader"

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


class JiraAttributeSource(AttributeSource):
    log_name = "jira"
    record_audiences = frozenset({ISSUE_READER})

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        if not isinstance(raw, Mapping) or not raw.get("custom"):
            return None
        attr_type = attribute_type(raw)
        field_id, name = str(raw.get("id") or ""), str(raw.get("name") or raw.get("untranslatedName") or "").strip()
        if attr_type is None or not field_id or not name:
            return None
        return FieldSpec(
            field_id=field_id, label=name, type=attr_type, audiences=self.record_audiences,
            aliases=tuple(str(c) for c in raw.get("clauseNames") or () if str(c) != field_id and "[" not in str(c)),
            # A multi select or a labels-like list holds several values: each is matched and grouped on its own.
            cardinality=Cardinality.MANY if _is_array(raw) else Cardinality.ONE,
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        if isinstance(raw, Mapping):
            if "value" in raw:
                child = raw.get("child")
                child_value = child.get("value") if isinstance(child, Mapping) else None
                return f"{raw['value']} / {child_value}" if child_value else raw["value"]
            if raw.get("name") is not None:
                return raw["name"]
            # An option given by id alone (no value, no name): the source holds a value we cannot read.
            return Unreadable.READ_FAILED if raw else None
        return raw

    def field_order(self, field_id: str) -> tuple[Any, ...]:
        return _field_order(field_id)


SOURCE = JiraAttributeSource()


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)


def catalog_definitions(
    fields: Iterable[Mapping[str, Any]], *, connector_id: str, connector_name: str,
) -> tuple[list[AttributeDefinition], int]:
    """The catalog entries of a site's filterable custom fields, by field id, and how many were left out past
    ``MAX_CATALOG_ATTRIBUTES_PER_CONNECTOR``."""
    found = attribute_kit_for(connector_id, connector_name).definitions(
        fields, max_definitions=MAX_CATALOG_ATTRIBUTES_PER_CONNECTOR, max_fetched=MAX_FETCHED_ATTRIBUTES,
    )
    return list(found.definitions), found.left_out


def fetched_definitions(definitions: Iterable[AttributeDefinition]) -> list[AttributeDefinition]:
    """The attributes an issue search asks Jira for: the first ``MAX_FETCHED_ATTRIBUTES`` by field id."""
    definitions = list(definitions)
    if not definitions:
        return []
    kit = attribute_kit_for(definitions[0].connector_id, definitions[0].connector_name)
    return list(kit.fetched(definitions, max_fetched=MAX_FETCHED_ATTRIBUTES).values())


def issue_attributes(
    fields: Mapping[str, Any], definitions: Mapping[str, AttributeDefinition],
) -> dict[str, Any]:
    """An issue's values, by catalog key, for the fields ``definitions`` (by Jira field id) names.
    A field the issue leaves empty is left out."""
    return attribute_kit.record_values(SOURCE, fields, definitions)
