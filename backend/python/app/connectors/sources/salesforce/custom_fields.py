"""Salesforce custom fields (``__c``), and the standard fields people filter on that no normalised field holds, as
attribute catalog entries and record attribute values: the catalog map.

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
``reference`` to a user                   PERSON           the user's id, the one the user sync links people by
``reference`` to a deal, case or task     REFERENCE        the record's id, its external id here
``reference`` to anything else            not an attribute an account, contact or lead is stored as no record, and
(or to several objects)                                    a lookup to several objects names no one kind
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

The standard fields in ``STANDARD_FIELDS`` are read as the connector reads every standard field a record shows
(``field_security.py``): one that field-level security hides from nobody who can read the object is open to whoever can
read the record (the connector marks it ``SHOWN_KEY``); one it hides from somebody, or whose rights could not be read, is
no attribute at all, so its value is never asked for. A record type is the ``RecordTypeId`` lookup, an enum whose options
are the object's record types (the describe answer's ``recordTypeInfos``), by id, with their names shown.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import AttributeKit
from app.connectors.core.attributes.source import AttributeSource, FieldSpec
from app.connectors.sources.salesforce.declaration import SALESFORCE_DECLARATION
from app.modules.attributes import source_refs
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

#: Per object, the standard fields people filter records on that no normalised field holds (an amount, a close date, a
#: case's status or priority each have one). Never rename one: the API name is part of the key.
STANDARD_FIELDS: dict[str, tuple[str, ...]] = {
    "Opportunity": ("StageName", "ForecastCategoryName", "LeadSource", "Type", "Probability", "RecordTypeId"),
    "Case": ("Origin", "Reason", "IsEscalated", "RecordTypeId"),
    "Task": (),
}
STANDARD_NAMES = frozenset(name for names in STANDARD_FIELDS.values() for name in names)
RECORD_TYPE_FIELD = "RecordTypeId"
#: Set by the connector on a standard field's describe item that field-level security hides from nobody who can read its
#: object.
SHOWN_KEY = "_shown_to_every_reader"
#: Set on the ``RecordTypeId`` describe item: the object's ``recordTypeInfos``.
RECORD_TYPES_KEY = "_record_types"
#: The objects a lookup may point at to be a REFERENCE: those whose records are stored.
REFERENCED_OBJECTS = frozenset({"Opportunity", "Case", "Task"})
USER_OBJECT = "User"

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


def is_standard_attribute(sobject: str, raw: Mapping[str, Any]) -> bool:
    return (raw.get("custom") is not True and str(raw.get("name") or "") in STANDARD_FIELDS.get(sobject, ())
            and not raw.get("deprecatedAndHidden"))


def lookup_kind(raw: Mapping[str, Any]) -> AttributeType | None:
    """PERSON for a lookup to users alone, REFERENCE for one to a single stored kind of record, else None."""
    targets = raw.get("referenceTo")
    if not isinstance(targets, list) or len(targets) != 1:
        return None
    if targets[0] == USER_OBJECT:
        return AttributeType.PERSON
    return AttributeType.REFERENCE if targets[0] in REFERENCED_OBJECTS else None


def describe_items(sobject: str, describe: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The definitions answer items of one object's describe: its fields, each marked with the object. Raises
    ``ValueError`` when the describe holds no field list, which must never read as "no custom fields"."""
    fields = describe.get("fields")
    if not isinstance(fields, list):
        raise ValueError("the describe answer holds no field list")
    record_types = describe.get("recordTypeInfos")
    out: list[Any] = []
    for f in fields:
        if not isinstance(f, dict):
            out.append(f)
            continue
        item = {**f, SOBJECT_KEY: sobject}
        if f.get("name") == RECORD_TYPE_FIELD:
            item[RECORD_TYPES_KEY] = record_types
        out.append(item)
    return out


def _record_type_options(raw: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    # Inactive record types stay: a record keeps its record type after it is deactivated.
    infos = raw.get(RECORD_TYPES_KEY)
    out: dict[str, str] = {}
    for info in infos if isinstance(infos, list) else ():
        if not isinstance(info, dict):
            continue
        type_id = str(info.get("recordTypeId") or "").strip()
        if type_id and type_id not in out:
            out[type_id] = str(info.get("name") or "").strip() or type_id
    return tuple(out.items())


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


def _stored(value: Any, ref: AttributeType | None) -> Any:  # noqa: ANN401
    """A lookup's id in its stored form; any other value as the row holds it."""
    if ref is None or value is None or value == "":
        return value
    try:
        return source_refs.account(value) if ref is AttributeType.PERSON else source_refs.record(value)
    except source_refs.InvalidRef:
        return None


def row_values(sobject: str, row: Mapping[str, Any], multi: frozenset[str],
               names: Iterable[str] | None = None,
               refs: Mapping[str, AttributeType] | None = None) -> dict[str, Any] | None:
    """A query row's attribute values by qualified name, with a multi-select picklist's string split into its values
    (``multi``: the qualified names of those) and a lookup's id in its stored form (``refs``: the type of each lookup,
    by qualified name). ``names``: the API names the query added for the attributes, custom and standard; None reads the
    custom fields alone.

    None when the query did not ask for them (the reindex check), so it never reads as every value cleared: the row
    holds no custom field, or, where no custom field is asked for, not every standard one. Salesforce lists every
    field a query selects on each row, empty ones as null."""
    wanted = list(names) if names is not None else []
    standard = [n for n in wanted if not n.endswith(CUSTOM_SUFFIX)]
    custom_asked = names is None or any(n.endswith(CUSTOM_SUFFIX) for n in wanted)
    out: dict[str, Any] = {}
    held_custom = False
    for name, value in row.items():
        if not name.endswith(CUSTOM_SUFFIX):
            continue
        held_custom = True
        qualified = qualified_name(sobject, name)
        if qualified in multi and isinstance(value, str):
            out[qualified] = [v.strip() for v in value.split(MULTI_SEPARATOR) if v.strip()]
        else:
            out[qualified] = _stored(value, (refs or {}).get(qualified))
    asked = held_custom if custom_asked else bool(standard) and all(n in row for n in standard)
    for name in standard:
        if name in row:
            qualified = qualified_name(sobject, name)
            value = row[name]
            out[qualified] = ([v.strip() for v in value.split(MULTI_SEPARATOR) if v.strip()]
                              if qualified in multi and isinstance(value, str) else value)
    return out if asked else None


class SalesforceAttributeSource(AttributeSource):
    log_name = "salesforce"
    record_audiences = frozenset({RECORD_READER})

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        sobject = str(raw.get(SOBJECT_KEY) or "")
        if sobject not in SOBJECTS:
            return None
        name, label = str(raw.get("name") or ""), str(raw.get("label") or "").strip()
        if is_custom_field(raw):
            # Field-level security can hide any custom field from any reader; nothing grants one yet.
            audiences = None
        elif is_standard_attribute(sobject, raw) and raw.get(SHOWN_KEY) is True:
            audiences = self.record_audiences
        else:
            return None
        type_ = str(raw.get("type") or "")
        if name == RECORD_TYPE_FIELD and audiences is not None:
            attr_type, cardinality, options = AttributeType.ENUM, Cardinality.ONE, _record_type_options(raw)
        elif type_ == "reference":
            ref = lookup_kind(raw) if audiences is None else None
            if ref is None:
                return None
            attr_type, cardinality, options = ref, Cardinality.ONE, ()
        else:
            kind = FIELD_TYPES.get(type_)
            if kind is None:
                return None
            attr_type, cardinality = kind
            options = _options(raw) if attr_type is AttributeType.ENUM else ()
        if not label:
            return None
        return FieldSpec(
            field_id=qualified_name(sobject, name), label=label, type=attr_type, cardinality=cardinality,
            aliases=(name,) if name != label else (), audiences=audiences, enum_values=options,
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        return raw

    def field_order(self, field_id: str) -> tuple[Any, ...]:
        # Describe has no creation order, so a new field can sort ahead of kept ones; coverage reads such a pushed-out
        # key as ``building``.
        # A standard field first: the few of them never push a custom field out of the fetched window once kept.
        sobject, _, name = field_id.partition(".")
        place = SOBJECTS.index(sobject) if sobject in SOBJECTS else len(SOBJECTS)
        return (place, name.endswith(CUSTOM_SUFFIX), name.lower(), name)

    def declaration(self) -> ConnectorDeclaration:
        return SALESFORCE_DECLARATION


SOURCE = SalesforceAttributeSource()


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)
