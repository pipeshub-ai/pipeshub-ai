"""Box item fields and metadata template fields as attribute catalog entries and record attribute values.

What a Box listing already returns for each item is read; no request is made per item. Two kinds of field:

- **Item fields** (kind ``item``): the item's tags, its classification's name and its shared link's access level. Box
  shows each of them to everyone who can open the item, so a value is open to the record's readers. Tags are a File
  (Full) and Folder (Full) field, at most 100 an item; ``classification`` is ``null`` when none is applied
  (https://developer.box.com/reference/resources/file--full/, read 2027-01-02).
- **Metadata template fields** (kind ``<scope>.<templateKey>``): the fields of the enterprise's metadata templates,
  listed by ``GET /metadata_templates/enterprise`` (marker paged, at most 1000 a page:
  https://developer.box.com/reference/get-metadata-templates-enterprise/, read 2027-01-02). A template's values come
  with the listing when it asks for ``metadata.<scope>.<templateKey>`` in ``fields``
  (https://developer.box.com/reference/get-folders-id-items/, read 2027-01-02).

==========================  ===============  ===================================================================
Box field type              Value kind       Why
==========================  ===============  ===================================================================
``enum``                    ENUM, one        the option's key is what an instance holds
``multiSelect``             ENUM, many       a list of option keys
``float``, ``integer``      NUMBER           ``integer`` is deprecated but still answered
``date``                    DATE             a date picker: a value at midnight UTC is kept as its calendar date
``string``                  KEYWORD          one line, matched as written
``taxonomy``                KEYWORD, many    an instance holds a list of the selected nodes' ids, a single-select
                                             field's too
==========================  ===============  ===================================================================

Every field, type and enum here is in Box's OpenAPI spec (https://github.com/box/box-openapi, ``openapi.json``, read
2027-01-02): ``MetadataTemplate`` and its ``fields[].type`` enum (``string``, ``float``, ``date``, ``enum``,
``multiSelect``, ``taxonomy``, ``integer``), ``File--Full.tags`` (at most 100), ``.classification.name`` (nullable),
``.shared_link.access`` (``open``, ``company``, ``collaborators``) and ``.metadata``. Field types also from
https://developer.box.com/guides/metadata/fields/ and the instance value forms (a list of node ids for
a taxonomy, a list for a multi-select) from https://developer.box.com/reference/post-files-id-metadata-id-id/, both
read 2027-01-02.

The key of a template field is ``<connector id>/<scope>.<templateKey>:<field id>``: the field's id, not its key, so a
field renamed in the template keeps its key. The field's display name is the label and its key an alias.

Who sees a template value: Box shows metadata to anyone who can view the item, but a template can be hidden from the web
app and kept for API use, and the catalog names each template and its options to every reader of the connector. Until
field grants are synced, every template field is RESTRICTED: its values are kept but never indexed or shown to anyone.

A listing reliably carries only a few templates: Box answers only the first two or three of the templates a ``fields``
list names (https://community.box.com/support-forum-47/api-does-not-return-all-applied-filled-metadata-templates-for-a-file-12247,
Box staff, 2025-05-22, read 2027-01-02). So at most ``MAX_LISTED_TEMPLATES`` templates are asked for; the other templates'
keys are defined but never fetched, so they read as unknown, never as absent.

Classification templates are not read as templates: the item's ``classification`` field carries the applied one.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import AttributeKit
from app.connectors.core.attributes.source import AttributeSource, FieldSpec
from app.modules.attributes.claims import Unreadable
from app.modules.attributes.definition import AttributeType, Cardinality

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

#: Whoever may open an item.
ITEM_READER = "item_reader"
#: Part of every item field's key: never change it.
ITEM_KIND = "item"
TAGS = "tags"
CLASSIFICATION = "classification"
SHARED_LINK_ACCESS = "shared_link_access"
#: Box's shared link access levels (File (Full) ``shared_link.access``).
SHARED_LINK_LEVELS: tuple[tuple[str, str], ...] = (
    ("open", "Anyone with the link"), ("company", "People in the company"), ("collaborators", "Invited people"),
)
#: The fields a listing adds for the item fields; ``shared_link`` is in every listing already.
ITEM_LISTING_FIELDS: tuple[str, ...] = (TAGS, CLASSIFICATION)
_ITEM_FIELDS: tuple[tuple[str, str, AttributeType, Cardinality], ...] = (
    (TAGS, "Tags", AttributeType.KEYWORD, Cardinality.MANY),
    (CLASSIFICATION, "Classification", AttributeType.KEYWORD, Cardinality.ONE),
    (SHARED_LINK_ACCESS, "Shared link access", AttributeType.ENUM, Cardinality.ONE),
)
_ITEM_ORDER = {name: place for place, (name, *_rest) in enumerate(_ITEM_FIELDS)}

#: The most templates one listing asks for (see the module docstring).
MAX_LISTED_TEMPLATES = 2
TEMPLATES_PAGE = 1000
# The classification template's key, always this one (OpenAPI ``ClassificationTemplate.templateKey``); the item's own
# ``classification`` field carries it.
_CLASSIFICATION_TEMPLATE = "securityClassification-6VMVochwUWo"

# In a definitions item: which of the two kinds it is, and for a template field its template.
ITEM_FIELD_KEY = "_item_field"
TEMPLATE_KEY = "_template"

_TYPES: dict[str, tuple[AttributeType, Cardinality]] = {
    "enum": (AttributeType.ENUM, Cardinality.ONE),
    "multiSelect": (AttributeType.ENUM, Cardinality.MANY),
    "float": (AttributeType.NUMBER, Cardinality.ONE),
    "integer": (AttributeType.NUMBER, Cardinality.ONE),
    "date": (AttributeType.DATE, Cardinality.ONE),
    "string": (AttributeType.KEYWORD, Cardinality.ONE),
    # An instance holds a list of node ids, one for a single-select taxonomy too.
    "taxonomy": (AttributeType.KEYWORD, Cardinality.MANY),
}
_MIDNIGHT = re.compile(r"(\d{4}-\d{2}-\d{2})T00:00:00(?:\.0+)?(?:Z|[+-]00:00)", re.ASCII)


def template_kind(template: Mapping[str, Any]) -> str:
    """``<scope>.<templateKey>``: what ``fields`` names the template by, and its fields' key part."""
    return f"{template.get('scope') or ''}.{template.get('templateKey') or ''}"


def listed_template(template: Mapping[str, Any]) -> bool:
    """Whether a template's fields are attributes: an enterprise template that is not a classification."""
    scope, key = str(template.get("scope") or ""), str(template.get("templateKey") or "")
    return bool(scope and key) and scope != "global" and key != _CLASSIFICATION_TEMPLATE


def item_definitions() -> list[dict[str, Any]]:
    return [{ITEM_FIELD_KEY: name} for name, *_rest in _ITEM_FIELDS]


def template_definitions(templates: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One definitions item per field of each template whose fields are attributes, carrying the template. Raises
    ``ValueError`` for a template whose field list is not a list of objects: read as empty, the save would drop that
    template's attributes from the catalog."""
    out: list[dict[str, Any]] = []
    for template in templates:
        if not listed_template(template):
            continue
        fields = template.get("fields")
        if fields is None:
            continue
        if not isinstance(fields, list) or not all(isinstance(f, dict) for f in fields):
            raise ValueError("a metadata template's field list is unreadable")
        info = {"scope": template.get("scope"), "templateKey": template.get("templateKey"),
                "displayName": template.get("displayName"), "hidden": template.get("hidden")}
        out.extend({**f, "_position": place, TEMPLATE_KEY: info} for place, f in enumerate(fields))
    return out


def _options(raw: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    # A malformed list reads as no options, never fails the pass: the options only label values.
    options = raw.get("options")
    out: dict[str, str] = {}
    for option in options if isinstance(options, list) else ():
        key = str(option.get("key") or "").strip() if isinstance(option, dict) else ""
        if key and key not in out:
            out[key] = key
    return tuple(out.items())


class BoxAttributeSource(AttributeSource):
    log_name = "box"
    record_audiences = frozenset({ITEM_READER})

    def __init__(self, places: Mapping[str, tuple[int, int]] | None = None) -> None:
        # Where each template field sits, by field id (``template_places``): the order needs the template, which a
        # field id alone does not name.
        self._places = dict(places or {})

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        if (item := raw.get(ITEM_FIELD_KEY)) is not None:
            found = next((f for f in _ITEM_FIELDS if f[0] == item), None)
            if found is None:
                return None
            name, label, attr_type, cardinality = found
            return FieldSpec(
                field_id=name, label=label, type=attr_type, cardinality=cardinality, kind=ITEM_KIND,
                audiences=self.record_audiences,
                enum_values=SHARED_LINK_LEVELS if name == SHARED_LINK_ACCESS else (),
            )
        template = raw.get(TEMPLATE_KEY)
        if not isinstance(template, dict):
            return None
        kind = _TYPES.get(str(raw.get("type") or ""))
        field_id, key = str(raw.get("id") or "").strip(), str(raw.get("key") or "").strip()
        label = str(raw.get("displayName") or "").strip() or key
        if kind is None or not field_id or not key or not label:
            return None
        attr_type, cardinality = kind
        return FieldSpec(
            field_id=field_id, label=label, type=attr_type, cardinality=cardinality, kind=template_kind(template),
            aliases=(key,) if key != label else (),
            # A template can be hidden from the web app, and the catalog names it to every reader; nothing grants one yet.
            audiences=None,
            enum_values=_options(raw) if attr_type is AttributeType.ENUM else (),
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        if isinstance(raw, bool):
            return Unreadable.READ_FAILED
        if isinstance(raw, (int, float)):
            return raw
        if isinstance(raw, str):
            midnight = _MIDNIGHT.fullmatch(raw)
            return midnight.group(1) if midnight else raw
        # No other value form is documented: anything else is not read.
        return Unreadable.READ_FAILED

    def field_order(self, field_id: str) -> tuple[Any, ...]:
        # Item fields first, then template fields by template and their place in it. A field of a template this pass
        # did not read (one a stored scope still holds) sorts last.
        place = _ITEM_ORDER.get(field_id)
        return (0, place, field_id) if place is not None else (1, self._places.get(field_id, (2**31, 0)), field_id)


def template_places(definitions: Iterable[Mapping[str, Any]]) -> dict[str, tuple[int, int]]:
    """Each template field's place, by field id: templates in the order of their keys, then each template's fields in
    the template's order. A template created later pushes one already fetched out of the window only when its key sorts
    first."""
    items = [d for d in definitions if isinstance(d.get(TEMPLATE_KEY), dict)]
    kinds = sorted({template_kind(d[TEMPLATE_KEY]) for d in items}, key=lambda k: (k.lower(), k))
    place = {k: i for i, k in enumerate(kinds)}
    out: dict[str, tuple[int, int]] = {}
    for d in items:
        field_id = str(d.get("id") or "").strip()
        if field_id:
            out[field_id] = (place[template_kind(d[TEMPLATE_KEY])], int(d.get("_position") or 0))
    return out


def item_values(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """An entry's item field values by field id; None when the listing did not ask for them (no ``tags``: Box answers a
    requested ``tags`` as a list, empty or not), so the record keeps what it holds.

    The SDK's ``to_dict``, which every entry is read through, drops a field whose value is null, so beside ``tags`` an
    absent ``classification`` or ``shared_link`` is one Box answered null: none applied."""
    if TAGS not in entry:
        return None
    tags, classification, link = entry.get(TAGS), entry.get(CLASSIFICATION), entry.get("shared_link")
    out: dict[str, Any] = {TAGS: tags if isinstance(tags, list) else Unreadable.READ_FAILED}
    if classification is None:
        out[CLASSIFICATION] = None
    elif isinstance(classification, dict) and isinstance(classification.get("name"), str):
        out[CLASSIFICATION] = classification["name"]
    else:
        out[CLASSIFICATION] = Unreadable.READ_FAILED
    access = link.get("access") if isinstance(link, dict) else None
    if link is None:
        out[SHARED_LINK_ACCESS] = None
    elif isinstance(access, str) and access:
        out[SHARED_LINK_ACCESS] = access.lower()
    else:
        out[SHARED_LINK_ACCESS] = Unreadable.READ_FAILED
    return out


def template_values(entry: Mapping[str, Any], templates: Mapping[str, Mapping[str, str]]) -> dict[str, Any]:
    """An entry's template field values by field id, for ``templates`` (``<scope>.<templateKey>`` to its field keys'
    ids), the ones its listing asked for. Called only for an entry ``item_values`` read, so an absent ``metadata`` (or
    scope, or template) is one Box answered without an instance: the item holds no value. A part that is not an object
    is unreadable."""
    metadata = entry.get("metadata")
    out: dict[str, Any] = {}
    for kind, fields in templates.items():
        scope, _, key = kind.partition(".")
        by_scope = metadata.get(scope) if isinstance(metadata, dict) else None
        instance = by_scope.get(key) if isinstance(by_scope, dict) else None
        if any(part is not None and not isinstance(part, dict) for part in (metadata, by_scope, instance)):
            out.update(dict.fromkeys(fields.values(), Unreadable.READ_FAILED))
            continue
        for field_key, field_id in fields.items():
            out[field_id] = instance.get(field_key) if instance else None
    return out


def attribute_kit_for(connector_id: str, connector_name: str,
                      places: Mapping[str, tuple[int, int]] | None = None) -> AttributeKit:
    return AttributeKit(BoxAttributeSource(places), connector_id, connector_name)
