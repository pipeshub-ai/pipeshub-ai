"""Drive labels as attribute catalog entries and file attribute values.

A label (Drive Labels API v2, ``labels.list`` with ``view=LABEL_VIEW_FULL``,
https://developers.google.com/workspace/drive/labels/reference/rest/v2/labels) holds typed fields; a file holds the
values of the labels applied to it. Field ids repeat across labels, so a key is
``<connector id>/<label id>:<field id>``. A label or field keeps its id when it is renamed, and so does its key.

Which field types are attributes (the ``type`` union of a label's Field):

- ``selectionOptions``: an enum of the choice ids (a choice keeps its id when renamed), many-valued with
  ``listOptions``;
- ``integerOptions``: a number; ``dateOptions``: a calendar date; ``textOptions``: a keyword;
- ``userOptions``: a person, by the Drive permission id the file's own people are stored under, many-valued with
  ``listOptions``.

A deleted label or field, and a draft never published, is no attribute. A disabled one stays on the files that hold it,
so it is kept and marked deprecated.

Values come from the file's ``labelInfo``, which ``files.list``, ``changes.list`` and ``files.get`` return for the label
ids named in ``includeLabels`` (https://developers.google.com/workspace/drive/api/reference/rest/v3/files), so reading
them costs no request of its own. ``labelInfo`` lists only the labels applied to the file, in the Label shape of
https://developers.google.com/workspace/drive/api/reference/rest/v3/Label: a field whose ``valueType`` is ``selection``,
``integer``, ``dateString``, ``text`` or ``user`` holds its values in the array of that name.

A field a file does not list is no value only where the listing asked for the field's label and its reader may read the
field: Drive leaves out a label its reader may not see, and that says nothing of the file. The connector names the
fields it asked for and its reader may read on the file's payload (``with_read_fields``); any other field reads as
unknown, never as empty.

Who sees a value: a label is shown only to the people and groups its admin chose, and a person who cannot see a label
does not see it on any file (https://knowledge.workspace.google.com/admin/security/get-started-as-a-classification-labels-admin).
So every attribute here is restricted to the label's readers and served to nobody until a grant for that audience exists.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import (
    AttributeKit,
    DefinitionsUnreadable,
    field_ref,
)
from app.connectors.core.attributes.source import AttributeSource, FieldSpec, Unreadable
from app.modules.attributes import source_refs
from app.modules.attributes.definition import AttributeType, Cardinality
from app.modules.attributes.keys import PART_SEPARATOR, InvalidKey, decode_part

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.modules.attributes.definition import AttributeDefinition

#: Anyone who can open the file.
FILE_READER = "file_reader"
#: The people a label's admin shows the label to.
LABEL_READER = "label_reader"

#: Where ``with_read_fields`` puts, on a file's payload, the field refs its listing asked for and its reader may read.
READABLE_FIELDS_KEY = "_pipeshubReadableLabelFields"
#: Where ``with_read_fields`` puts the many-valued field refs among those asked for: a file's Field gives every value
#: as an array, and only the label's definition says whether one value is a list of one.
MANY_FIELDS_KEY = "_pipeshubManyValuedLabelFields"

_PUBLISHED = "PUBLISHED"
_DISABLED = "DISABLED"
# UNPUBLISHED_DRAFT, DELETED and STATE_UNSPECIFIED hold no value a file can carry.
_LIVE_STATES = frozenset({_PUBLISHED, _DISABLED})

_TYPES: dict[str, AttributeType] = {
    "selectionOptions": AttributeType.ENUM,
    "integerOptions": AttributeType.NUMBER,
    "dateOptions": AttributeType.DATE,
    "textOptions": AttributeType.KEYWORD,
    "userOptions": AttributeType.PERSON,
}
_MULTI_CAPABLE = frozenset({"selectionOptions", "userOptions"})
# A file's Field value type to the array that holds its values.
_VALUE_ARRAYS = {"selection": "selection", "integer": "integer", "dateString": "dateString", "text": "text",
                 "user": "user"}


class MalformedLabels(DefinitionsUnreadable):
    """A label without an id, or whose fields are not a list of objects: an unreadable answer, not an empty label.
    Read as empty, the save would drop the label's attributes from the catalog."""

    def __init__(self, malformed: int) -> None:
        super().__init__(f"{malformed} label(s) unreadable")
        self.malformed = malformed


def _state(obj: Mapping[str, Any]) -> str:
    lifecycle = obj.get("lifecycle")
    return str(lifecycle.get("state") or "") if isinstance(lifecycle, dict) else ""


def _name(obj: Mapping[str, Any], key: str) -> str:
    props = obj.get("properties")
    return str(props.get(key) or "").strip() if isinstance(props, dict) else ""


def label_definitions(labels: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One definitions item per field of each live label, carrying the label's id, title and state. A draft or deleted
    label adds none; one whose id or fields are unreadable refuses the whole pass (``MalformedLabels``)."""
    out: list[dict[str, Any]] = []
    malformed = 0
    for label in labels:
        if not isinstance(label, dict):
            malformed += 1
            continue
        state = _state(label)
        if not state:
            # The full view always holds a lifecycle: one not read could be a draft or a deleted label.
            malformed += 1
            continue
        if state not in _LIVE_STATES:
            continue
        label_id = label.get("id")
        fields = label.get("fields", [])
        if not label_id or not isinstance(fields, list) or not all(isinstance(f, dict) and _state(f) for f in fields):
            malformed += 1
            continue
        out.extend({**f, "label_id": str(label_id), "label_title": _name(label, "title"), "label_state": state}
                   for f in fields)
    if malformed:
        raise MalformedLabels(malformed)
    return out


def readable_fields(labels: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """The field refs of ``labels`` (one reader's ``labels.list`` answer in the full view) that reader may read: the
    label's and the field's ``appliedCapabilities.canRead``. A label or field that does not say is not readable."""
    out: set[str] = set()
    for label in labels:
        if not isinstance(label, dict) or not label.get("id") or not _can_read(label):
            continue
        for f in label.get("fields") or ():
            if isinstance(f, dict) and f.get("id") and _can_read(f):
                try:
                    out.add(field_ref(str(label["id"]), str(f["id"])))
                except InvalidKey:
                    continue
    return frozenset(out)


def _can_read(obj: Mapping[str, Any]) -> bool:
    caps = obj.get("appliedCapabilities")
    return isinstance(caps, dict) and caps.get("canRead") is True


def label_ids(fetched: Iterable[str]) -> list[str]:
    """The label ids ``fetched`` field refs belong to, once each in first-seen order: what ``includeLabels`` names."""
    out: dict[str, None] = {}
    for ref in fetched:
        label_id = label_of(ref)
        if label_id:
            out[label_id] = None
    return list(out)


def label_of(ref: str) -> str:
    """The label id a field ref belongs to; empty for one that does not parse."""
    part = ref.partition(PART_SEPARATOR)[0]
    try:
        return decode_part(part)
    except InvalidKey:
        return ""


def with_read_fields(metadata: Mapping[str, Any], fetched: Mapping[str, AttributeDefinition],
                     readable: Iterable[str]) -> dict[str, Any]:
    """A copy of a file's payload naming, of the ``fetched`` fields its listing asked for, the ones its reader may read
    (``readable``) and the many-valued ones."""
    return {
        **metadata,
        READABLE_FIELDS_KEY: frozenset(readable) & frozenset(fetched),
        MANY_FIELDS_KEY: frozenset(ref for ref, d in fetched.items() if d.cardinality is Cardinality.MANY),
    }


def _user(raw: object) -> object:
    # The permission id is the account id the file's owners and editors are stored under (``drive_people``).
    if not isinstance(raw, dict) or not raw.get("permissionId"):
        return Unreadable.READ_FAILED
    try:
        return source_refs.account(raw["permissionId"])
    except source_refs.InvalidRef:
        return Unreadable.READ_FAILED


def _integer(raw: object) -> object:
    # Drive gives an integer field's values as int64 strings.
    try:
        return int(str(raw))
    except ValueError:
        return Unreadable.READ_FAILED


def _field_value(field: Mapping[str, Any], *, many: bool) -> object:
    value_type = str(field.get("valueType") or "")
    array = _VALUE_ARRAYS.get(value_type)
    if array is None:
        return Unreadable.READ_FAILED  # a type Drive added since: not read, so not known
    items = field.get(array)
    if items is None:
        return None
    if not isinstance(items, list):
        return Unreadable.READ_FAILED
    if value_type == "user":
        items = [_user(u) for u in items]
    elif value_type == "integer":
        items = [_integer(i) for i in items]
    if any(isinstance(i, Unreadable) for i in items):
        return Unreadable.READ_FAILED
    if many:
        return items
    # A one-valued field holds a value, never a list of one; more than one is no value of its key.
    return items[0] if len(items) == 1 else (None if not items else Unreadable.READ_FAILED)


class DriveLabelAttributeSource(AttributeSource):
    log_name = "drive_labels"
    record_audiences = frozenset({FILE_READER})
    field_ids_per_kind = True

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        """``raw`` is an item of ``label_definitions``."""
        label_id, field_id = str(raw.get("label_id") or ""), str(raw.get("id") or "")
        state = _state(raw)
        label_state = str(raw.get("label_state") or "")
        if not label_id or not field_id or state not in _LIVE_STATES or label_state not in _LIVE_STATES:
            return None
        kind = next((k for k in _TYPES if isinstance(raw.get(k), dict)), None)
        if kind is None:
            return None
        options = raw[kind]
        display = _name(raw, "displayName")
        title = str(raw.get("label_title") or "").strip()
        enum_values: tuple[tuple[str, str], ...] = ()
        if kind == "selectionOptions":
            enum_values = tuple(
                (str(c["id"]), _name(c, "displayName") or str(c["id"]))
                for c in options.get("choices") or () if isinstance(c, dict) and c.get("id")
            )
        return FieldSpec(
            field_id=field_id,
            label=f"{title}: {display}" if title and display else display,
            type=_TYPES[kind],
            cardinality=Cardinality.MANY if kind in _MULTI_CAPABLE and "listOptions" in options else Cardinality.ONE,
            audiences=frozenset({LABEL_READER}),
            aliases=(display,) if title and display else (),
            enum_values=enum_values,
            kind=label_id,
            deprecated=_DISABLED in (state, label_state),
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        if isinstance(raw, Unreadable):
            return raw
        if isinstance(raw, (str, int)) and not isinstance(raw, bool):
            return raw
        return Unreadable.READ_FAILED

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        """A file's values by ``field_ref``, from the ``labelInfo`` its listing returned. What the payload does not hold
        in a shape Drive documents was not read: a missing or malformed ``labelInfo`` leaves every field its listing
        asked for unknown, a label whose fields are not a map leaves its own fields unknown, and a label without its id
        leaves every field no other label gave unknown (it may be any of them)."""
        readable = record.get(READABLE_FIELDS_KEY)
        readable = readable if isinstance(readable, (set, frozenset)) else frozenset()
        info = record.get("labelInfo")
        labels = info.get("labels") if isinstance(info, dict) else None
        if not isinstance(labels, list):
            return dict.fromkeys(readable, Unreadable.READ_FAILED)
        many = record.get(MANY_FIELDS_KEY)
        many = many if isinstance(many, (set, frozenset)) else frozenset()
        out: dict[str, Any] = {}
        unread_labels: set[str] = set()
        any_unread = False
        for label in labels:
            if not isinstance(label, dict) or not label.get("id"):
                any_unread = True
                continue
            label_id = str(label["id"])
            fields = label.get("fields")
            if not isinstance(fields, dict):
                unread_labels.add(label_id)
                continue
            for field_id, field in fields.items():
                try:
                    ref = field_ref(label_id, str(field_id))
                except InvalidKey:
                    continue
                out[ref] = _field_value(field, many=ref in many) if isinstance(field, dict) else Unreadable.READ_FAILED
        for ref in readable:
            if ref not in out and (any_unread or label_of(ref) in unread_labels):
                out[ref] = Unreadable.READ_FAILED
        return out

    def unlisted_field(self, record: Mapping[str, Any], field_ref: str) -> Unreadable | None:
        """A field its listing asked for and its reader may read holds no value when the file does not list it; any
        other was not read."""
        readable = record.get(READABLE_FIELDS_KEY)
        if isinstance(readable, (set, frozenset)) and field_ref in readable:
            return None
        return Unreadable.READ_FAILED


SOURCE = DriveLabelAttributeSource()


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)


__all__ = [
    "FILE_READER",
    "LABEL_READER",
    "MANY_FIELDS_KEY",
    "READABLE_FIELDS_KEY",
    "SOURCE",
    "DriveLabelAttributeSource",
    "MalformedLabels",
    "attribute_kit_for",
    "label_definitions",
    "label_ids",
    "label_of",
    "readable_fields",
    "with_read_fields",
]
