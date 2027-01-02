"""Jira custom fields as attribute catalog entries and record attribute values.

Jira's field list (``/rest/api/3/field``, ``/rest/api/2/field``) says each custom
field's id, name and type (``schema.type``, ``schema.items`` for a list, ``schema.custom``
for the custom type). A field becomes a catalog attribute when its values can be
filtered and counted: numbers, dates, single and multi selects, cascading selects,
labels-like string lists, short text and URLs, version and group pickers, the Team
field, and user pickers. Long text belongs to text search. A user picker's value is a person
(``u:<accountId>``, the id the user sync stores), resolved at plan time like any
PERSON attribute; the issue's own assignee, reporter and creator stay person roles.
A project picker is left out: it may name a project the reader cannot open.
Sprints and story points are read as the ticket's iterations and points
(``work_fields.py``), so they are not attributes here.

Jira has no per-user field security of its own (a field configuration hides a field
for a project, not for a person), so a field of one of Jira's own types is visible to
whoever may read the issue. A type an app defines (a Forge or Connect field) may
be hidden by that app from some readers, which the field list does not say: such a
field is RESTRICTED.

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
from app.modules.attributes import source_refs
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

_BUILT_IN = "com.atlassian.jira.plugin.system.customfieldtypes:"
#: Jira's built-in custom field types, by the type keys ``POST /rest/api/3/field`` lists (``CustomFieldDefinitionJsonBean``
#: in the REST v3 spec), each with its attribute type and whether it holds one value or several (the spec's default
#: value kinds: ``user.single`` / ``multi.user.select``, ``version.single`` / ``version.multiple``,
#: ``grouppicker.single`` / ``grouppicker.multiple``, ``option.single`` / ``option.multiple``). A user picker's, version
#: picker's and group picker's type is taken only from here, never from ``schema.type``.
_BUILT_IN_TYPES: dict[str, tuple[AttributeType, Cardinality]] = {
    **{_BUILT_IN + k: v for k, v in {
        "select": (AttributeType.KEYWORD, Cardinality.ONE),
        "radiobuttons": (AttributeType.KEYWORD, Cardinality.ONE),
        "multiselect": (AttributeType.KEYWORD, Cardinality.MANY),
        "multicheckboxes": (AttributeType.KEYWORD, Cardinality.MANY),
        "cascadingselect": (AttributeType.KEYWORD, Cardinality.ONE),
        "datepicker": (AttributeType.DATE, Cardinality.ONE),
        "datetime": (AttributeType.DATE, Cardinality.ONE),
        "float": (AttributeType.NUMBER, Cardinality.ONE),
        "importid": (AttributeType.NUMBER, Cardinality.ONE),
        "labels": (AttributeType.KEYWORD, Cardinality.MANY),
        "textfield": (AttributeType.KEYWORD, Cardinality.ONE),
        "url": (AttributeType.KEYWORD, Cardinality.ONE),
        "readonlyfield": (AttributeType.KEYWORD, Cardinality.ONE),
        "userpicker": (AttributeType.PERSON, Cardinality.ONE),
        "multiuserpicker": (AttributeType.PERSON, Cardinality.MANY),
        "version": (AttributeType.KEYWORD, Cardinality.ONE),
        "multiversion": (AttributeType.KEYWORD, Cardinality.MANY),
        "grouppicker": (AttributeType.KEYWORD, Cardinality.ONE),
        "multigrouppicker": (AttributeType.KEYWORD, Cardinality.MANY),
    }.items()},
    # The Team field: its schema type is ``any``; its value is a team by ``name``
    # (https://developer.atlassian.com/platform/teams/components/team-field-in-jira-rest-api).
    "com.atlassian.teams:rm-teams-custom-field-team": (AttributeType.KEYWORD, Cardinality.ONE),
}
#: Any other custom type (Jira Software's, an app's) is typed by ``schema.type``, and only as a number, a date, an option
#: or a string: never a person, a version or a group. These are the types a Forge custom field declares
#: (https://developer.atlassian.com/platform/forge/manifest-reference/modules/jira-custom-field/) plus ``option``, which
#: the REST v3 spec's field examples show; ``option-with-child`` has no official source, so such a field is left out.
_SCALAR_TYPES: dict[str, AttributeType] = {
    "number": AttributeType.NUMBER,
    "date": AttributeType.DATE,
    "datetime": AttributeType.DATE,
    "string": AttributeType.KEYWORD,
    "option": AttributeType.KEYWORD,
}
_ARRAY_ITEMS: dict[str, AttributeType] = {"option": AttributeType.KEYWORD, "string": AttributeType.KEYWORD}
#: Custom type namespaces of Jira's own fields: the built-in types, Jira Software's and the Team field. Jira shows their
#: values to every reader of the issue. Any other type is an app's, whose values the app may hide from some readers: a
#: Connect app's type is keyed under a ``com.atlassian.`` plugin namespace too, so no broader prefix is open.
_JIRA_OWN_TYPE_PREFIXES = (_BUILT_IN, "com.pyxis.greenhopper.jira:", "com.atlassian.teams:")
#: Custom types whose values are long text, a project the reader may not open, or machinery, not values to filter on.
_SKIPPED_CUSTOM = frozenset({
    _BUILT_IN + "textarea",
    _BUILT_IN + "project",
    "com.pyxis.greenhopper.jira:gh-lexo-rank",
    "com.pyxis.greenhopper.jira:gh-epic-color",
    "com.pyxis.greenhopper.jira:gh-sprint",
    "com.pyxis.greenhopper.jira:gh-epic-link",
})


def _custom(field_def: Mapping[str, Any]) -> str:
    schema = field_def.get("schema") or {}
    return str(schema.get("custom") or "") if isinstance(schema, Mapping) else ""


def attribute_type(field_def: Mapping[str, Any]) -> AttributeType | None:
    schema = field_def.get("schema") or {}
    custom = _custom(field_def)
    if not isinstance(schema, Mapping) or custom in _SKIPPED_CUSTOM:
        return None
    if custom in _BUILT_IN_TYPES:
        return _BUILT_IN_TYPES[custom][0]
    if custom.startswith(_BUILT_IN):
        # A built-in type the spec does not list: not typed from a guess.
        return None
    kind = str(schema.get("type") or "")
    if kind == "array":
        return _ARRAY_ITEMS.get(str(schema.get("items") or ""))
    return _SCALAR_TYPES.get(kind)


def _cardinality(field_def: Mapping[str, Any]) -> Cardinality:
    custom = _custom(field_def)
    if custom in _BUILT_IN_TYPES:
        return _BUILT_IN_TYPES[custom][1]
    schema = field_def.get("schema") or {}
    return Cardinality.MANY if isinstance(schema, Mapping) and str(schema.get("type") or "") == "array" else Cardinality.ONE


def _audiences(field_def: Mapping[str, Any]) -> frozenset[str] | None:
    """Every issue reader for a field of Jira's own type; None (not said, so restricted) for an app's."""
    return JiraAttributeSource.record_audiences if _custom(field_def).startswith(_JIRA_OWN_TYPE_PREFIXES) else None


def _person(user: Mapping[str, Any]) -> Any:  # noqa: ANN401
    """A user picker's value in the stored PERSON form; a user with no usable account id is a value we cannot read,
    never an empty one."""
    try:
        return source_refs.account(user.get("accountId"))
    except source_refs.InvalidRef:
        return Unreadable.READ_FAILED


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
            field_id=field_id, label=name, type=attr_type, audiences=_audiences(raw),
            aliases=tuple(str(c) for c in raw.get("clauseNames") or () if str(c) != field_id and "[" not in str(c)),
            # A multi select or a labels-like list holds several values: each is matched and grouped on its own.
            cardinality=_cardinality(raw),
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        if isinstance(raw, Mapping):
            if "accountId" in raw or "accountType" in raw:
                return _person(raw)
            if "value" in raw:
                child = raw.get("child")
                child_value = child.get("value") if isinstance(child, Mapping) else None
                return f"{raw['value']} / {child_value}" if child_value else raw["value"]
            if raw.get("isVisible") is False:
                # A team the connector's account may not see is named for it alone: not a value every reader sees.
                return Unreadable.READ_FAILED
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
