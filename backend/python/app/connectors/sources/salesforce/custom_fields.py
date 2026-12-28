"""Salesforce custom fields (``__c``) as attribute catalog entries and record attribute values: the catalog map.

The sObject describe answer (``GET /services/data/vXX.X/sobjects/{sObject}/describe``), which the sync already reads
once per object to keep its queries to readable fields, lists each field with its API name, label, type, ``custom``
and ``calculated`` flags and, for a picklist, its values. The record steps' SOQL queries select the custom fields
too, so the values come with the rows the sync already pages through: no request per record.

========================================  ===============  ======================================================
Salesforce type (describe ``type``)       Value kind       Why
========================================  ===============  ======================================================
``picklist``                              ENUM, one        the API value is stored, its label shown
``multipicklist``                         ENUM, many       Salesforce returns one ``;``-separated string
``boolean``                               BOOL
``int``, ``long``, ``double``,            NUMBER
``currency``, ``percent``
``date``, ``datetime``                    DATE
``string``, ``combobox``, ``email``,      KEYWORD          one short line, matched as written
``phone``, ``url``
``textarea`` (text area, long text area,  not an attribute long text belongs to text search, and a custom field's
rich text area)                                            text is as restricted as its value (below)
``reference``                             not an attribute a link to another record, not a value
``encryptedstring``                       not an attribute never stored as a filter
``address``, ``location``, ``time``,      not an attribute compound or machinery values with no filter kind yet
``base64``, ``id``, ``anyType``, others
========================================  ===============  ======================================================

A formula field (``calculated``) is kept with its return type; Salesforce computes it, the sync stores what it reads.

The key is ``<connector id>/<sObject>.<field API name>``, Salesforce's own qualified field name (the ``Field`` of a
``FieldPermissions`` row): the API name, not the label, so renaming a label keeps the key, and two objects' fields of
one API name stay two keys. The label is the attribute's label and the API name an alias.

Who sees a value: field-level security (profiles and permission sets) decides per user whether a custom field can be
read, and the describe answer only says what the connected user can read. Until field grants are synced, every custom
field is RESTRICTED: its values are kept but never indexed or shown to anyone.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import AttributeKit
from app.connectors.core.attributes.source import AttributeSource, FieldSpec
from app.connectors.sources.salesforce.declaration import SALESFORCE_DECLARATION
from app.modules.attributes.definition import AttributeType, Cardinality

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.connectors.core.interfaces.connector.declaration import (
        ConnectorDeclaration,
    )

#: Whoever may open a record. Field-level security can hide any custom field from any of them.
RECORD_READER = "record_reader"

#: The objects whose records the sync stores and whose custom fields are attributes, in the order their fields are
#: kept. An Account is stored as a record group, which holds no attribute values, so its fields are not listed.
SOBJECTS: tuple[str, ...] = ("Opportunity", "Case", "Task")
#: The describe answer item's object, which the describe item itself does not carry.
SOBJECT_KEY = "_sobject"

CUSTOM_SUFFIX = "__c"
MULTI_SEPARATOR = ";"

#: Describe type -> (value kind, cardinality). A type not listed is not an attribute.
FIELD_TYPES: dict[str, tuple[AttributeType, Cardinality]] = {
    "picklist": (AttributeType.ENUM, Cardinality.ONE),
    "multipicklist": (AttributeType.ENUM, Cardinality.MANY),
    "boolean": (AttributeType.BOOL, Cardinality.ONE),
    "int": (AttributeType.NUMBER, Cardinality.ONE),
    "long": (AttributeType.NUMBER, Cardinality.ONE),
    "double": (AttributeType.NUMBER, Cardinality.ONE),
    "currency": (AttributeType.NUMBER, Cardinality.ONE),
    "percent": (AttributeType.NUMBER, Cardinality.ONE),
    "date": (AttributeType.DATE, Cardinality.ONE),
    "datetime": (AttributeType.DATE, Cardinality.ONE),
    "string": (AttributeType.KEYWORD, Cardinality.ONE),
    "combobox": (AttributeType.KEYWORD, Cardinality.ONE),
    "email": (AttributeType.KEYWORD, Cardinality.ONE),
    "phone": (AttributeType.KEYWORD, Cardinality.ONE),
    "url": (AttributeType.KEYWORD, Cardinality.ONE),
}
#: Types left out on purpose, so a reader of the map sees they were weighed (see the table above).
NOT_ATTRIBUTES = frozenset({
    "textarea", "reference", "encryptedstring", "address", "location", "time", "base64", "id", "anyType",
})


def qualified_name(sobject: str, field_name: str) -> str:
    return f"{sobject}.{field_name}"


def is_custom_field(raw: Mapping[str, Any]) -> bool:
    name = str(raw.get("name") or "")
    return raw.get("custom") is True and name.endswith(CUSTOM_SUFFIX) and not raw.get("deprecatedAndHidden")


def describe_items(sobject: str, describe: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The definitions answer items of one object's describe: its fields, each marked with the object. Raises
    ``ValueError`` when the describe holds no field list, which must never read as "no custom fields"."""
    fields = describe.get("fields")
    if not isinstance(fields, list):
        raise ValueError("the describe answer holds no field list")
    return [{**f, SOBJECT_KEY: sobject} if isinstance(f, dict) else f for f in fields]


def _options(raw: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    # Inactive values stay: a record keeps a value after it is deactivated.
    # A malformed list reads as no options, never fails the definitions pass: the options only label values.
    options = raw.get("picklistValues")
    out: dict[str, str] = {}
    for option in options if isinstance(options, list) else ():
        if not isinstance(option, dict):
            continue
        value = str(option.get("value") or "").strip()
        if value and value not in out:
            out[value] = str(option.get("label") or value).strip() or value
    return tuple(out.items())


def selected_fields(definitions: Iterable[Any], sobject: str) -> list[str]:
    """The API names of ``sobject``'s fields among the fetched definitions' source field ids, in order."""
    prefix = f"{sobject}."
    return [fid[len(prefix):] for fid in definitions if isinstance(fid, str) and fid.startswith(prefix)]


def row_values(sobject: str, row: Mapping[str, Any], multi: frozenset[str]) -> dict[str, Any] | None:
    """A query row's custom field values by qualified name, with a multi-select picklist's string split into its
    values (``multi``: the qualified names of those). None when the row holds no custom field at all, so a query that
    did not ask for them never reads as every value cleared."""
    out: dict[str, Any] = {}
    asked = False
    for name, value in row.items():
        if not name.endswith(CUSTOM_SUFFIX):
            continue
        asked = True
        qualified = qualified_name(sobject, name)
        if qualified in multi and isinstance(value, str):
            out[qualified] = [v.strip() for v in value.split(MULTI_SEPARATOR) if v.strip()]
        else:
            out[qualified] = value
    return out if asked else None


class SalesforceAttributeSource(AttributeSource):
    log_name = "salesforce"
    record_audiences = frozenset({RECORD_READER})

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        sobject = str(raw.get(SOBJECT_KEY) or "")
        if sobject not in SOBJECTS or not is_custom_field(raw):
            return None
        kind = FIELD_TYPES.get(str(raw.get("type") or ""))
        name, label = str(raw["name"]), str(raw.get("label") or "").strip()
        if kind is None or not label:
            return None
        attr_type, cardinality = kind
        return FieldSpec(
            field_id=qualified_name(sobject, name), label=label, type=attr_type, cardinality=cardinality,
            aliases=(name,) if name != label else (),
            # Field-level security can hide any custom field from any reader; nothing grants one yet.
            audiences=None,
            enum_values=_options(raw) if attr_type is AttributeType.ENUM else (),
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        return raw

    def field_order(self, field_id: str) -> tuple[Any, ...]:
        # Describe has no creation order, so a new field can sort ahead of kept ones; coverage reads such a pushed-out
        # key as ``building``.
        sobject, _, name = field_id.partition(".")
        place = SOBJECTS.index(sobject) if sobject in SOBJECTS else len(SOBJECTS)
        return (place, name.lower(), name)

    def declaration(self) -> ConnectorDeclaration:
        return SALESFORCE_DECLARATION


SOURCE = SalesforceAttributeSource()


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)
