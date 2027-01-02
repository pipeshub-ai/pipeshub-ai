"""A small Drive labels world for the attribute adapter: labels in the Labels API v2 full view
(https://developers.google.com/workspace/drive/labels/reference/rest/v2/labels) and files whose ``labelInfo`` is in the
Drive v3 Label shape (https://developers.google.com/workspace/drive/api/reference/rest/v3/Label).

What it holds on purpose: one field id (``f1``) in two labels with other types, a single and a list selection, a
person field by permission id, an integer given as an int64 string, a disabled field, a deleted field, a draft label and
a deleted label, a file with no labels, a file its reader may not read a label of, and a choice a file still holds
after it left the label.
"""

from __future__ import annotations

import copy
from typing import Any

from app.connectors.core.attributes.kit import AttributeKit, field_ref
from app.connectors.sources.google.common.drive_label_attributes import (
    FILE_READER,
    SOURCE,
    label_definitions,
    with_read_fields,
)

CONTRACT = "lbl-contract"
REVIEW = "lbl-review"
DRAFT = "lbl-draft"
GONE = "lbl-gone"

_PUBLISHED = {"state": "PUBLISHED"}
_CAN_READ = {"canRead": True, "canSearch": True, "canWrite": False}


def _choice(choice_id: str, name: str) -> dict[str, Any]:
    return {"id": choice_id, "properties": {"displayName": name}, "lifecycle": _PUBLISHED}


def _field(field_id: str, name: str, options: dict[str, Any], *, state: str = "PUBLISHED") -> dict[str, Any]:
    return {"id": field_id, "queryKey": f"labels/x.{field_id}", "properties": {"displayName": name},
            "lifecycle": {"state": state}, "appliedCapabilities": _CAN_READ, **options}


def _label(label_id: str, title: str, fields: list[dict[str, Any]], *, state: str = "PUBLISHED") -> dict[str, Any]:
    return {"name": f"labels/{label_id}", "id": label_id, "revisionId": "3", "labelType": "SHARED",
            "properties": {"title": title}, "lifecycle": {"state": state}, "appliedCapabilities": {"canRead": True},
            "fields": fields}


LABELS: list[dict[str, Any]] = [
    _label(CONTRACT, "Contract", [
        _field("f1", "Stage", {"selectionOptions": {"choices": [_choice("c-draft", "Draft"),
                                                                _choice("c-signed", "Signed")]}}),
        _field("f2", "Regions", {"selectionOptions": {"listOptions": {}, "choices": [_choice("r-eu", "EU"),
                                                                                     _choice("r-us", "US")]}}),
        _field("f3", "Value", {"integerOptions": {"minValue": "0"}}),
        _field("f4", "Signed on", {"dateOptions": {"dateFormatType": "LONG_DATE"}}),
        _field("f5", "Counterparty", {"textOptions": {"maxLength": 100}}),
        _field("f6", "Approver", {"userOptions": {}}),
        _field("f7", "Old code", {"textOptions": {}}, state="DISABLED"),
        _field("f8", "Dropped", {"integerOptions": {}}, state="DELETED"),
    ]),
    # The same field id as a number on another label.
    _label(REVIEW, "Review", [
        _field("f1", "Score", {"integerOptions": {}}),
        _field("f2", "Reviewers", {"userOptions": {"listOptions": {}}}),
    ]),
    _label(DRAFT, "Draft label", [_field("d1", "Unpublished", {"textOptions": {}})], state="UNPUBLISHED_DRAFT"),
    _label(GONE, "Gone", [_field("g1", "Gone", {"integerOptions": {}})], state="DELETED"),
]

DEFINITIONS = label_definitions(LABELS)


def ref(label_id: str, field_id: str) -> str:
    return field_ref(label_id, field_id)


_ATTRIBUTE_FIELDS = {CONTRACT: ("f1", "f2", "f3", "f4", "f5", "f6", "f7"), REVIEW: ("f1", "f2")}
ATTRIBUTE_IDS = frozenset(ref(label, f) for label, fields in _ATTRIBUTE_FIELDS.items() for f in fields)
#: Every field is restricted: a label is shown only to the people its admin chose, never to every reader of a file.
HIDDEN = {FILE_READER: ATTRIBUTE_IDS}


def _user(permission_id: str) -> dict[str, Any]:
    return {"kind": "drive#user", "displayName": "Someone", "permissionId": permission_id, "me": False}


def _value(value_type: str, values: list[Any]) -> dict[str, Any]:
    return {"kind": "drive#labelField", "valueType": value_type, value_type: values}


def _file(file_id: str, labels: dict[str, dict[str, dict[str, Any]]]) -> dict[str, Any]:
    return {"id": file_id, "name": f"{file_id}.pdf", "mimeType": "application/pdf",
            "labelInfo": {"labels": [{"kind": "drive#label", "id": lid, "revisionId": "3", "fields": fields}
                                     for lid, fields in labels.items()]}}


_FILES: list[dict[str, Any]] = [
    _file("file-signed", {
        CONTRACT: {"f1": _value("selection", ["c-signed"]), "f2": _value("selection", ["r-eu", "r-us"]),
                   "f3": _value("integer", ["120000"]), "f4": _value("dateString", ["2026-03-01"]),
                   "f5": _value("text", ["Example Corp"]), "f6": _value("user", [_user("0111")]),
                   "f7": _value("text", ["LEGACY-9"])},
        REVIEW: {"f1": _value("integer", ["4"]), "f2": _value("user", [_user("0222"), _user("0333")])},
    }),
    # A choice removed from the label that the file still holds, and one region.
    _file("file-retired", {CONTRACT: {"f1": _value("selection", ["c-removed"]), "f2": _value("selection", ["r-eu"])}}),
    # No label applied.
    _file("file-plain", {}),
]


def _readable(fetched: dict[str, Any], file_id: str) -> frozenset[str]:
    # The reader of the last file may not read the Review label: its fields are not read there, never empty.
    return frozenset(r for r in fetched if not (file_id == "file-plain" and r.startswith(REVIEW)))


def files_for(definitions: list[dict[str, Any]], files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``files`` as the connector hands them to the kit: each naming the fields its listing asked for and may read."""
    fetched = AttributeKit(SOURCE, "drive-1", "DRIVE WORKSPACE").definitions(definitions).fetched
    return [with_read_fields(f, fetched, _readable(fetched, f["id"])) for f in files]


FILES = files_for(DEFINITIONS, _FILES)


def renamed(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**d, "label_title": f"{d['label_title']} (renamed)",
             "properties": {**d["properties"], "displayName": f"{d['properties']['displayName']} (renamed)"}}
            for d in definitions]


def _other(field: dict[str, Any]) -> dict[str, Any]:
    value_type = field["valueType"]
    other: dict[str, list[Any]] = {"selection": ["twin-choice"], "integer": ["1000"], "dateString": ["1999-12-31"],
                                   "text": ["twin-value"], "user": [_user("0999")]}
    return _value(value_type, other[value_type])


def twin(world: tuple[list[dict[str, Any]], list[dict[str, Any]]],
         field_ids: frozenset[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    definitions, files = copy.deepcopy(world)
    for d in definitions:
        if ref(d["label_id"], d["id"]) in field_ids:
            d["properties"]["displayName"] = f"Twin {d['properties']['displayName']}"
            selection = d.get("selectionOptions")
            if isinstance(selection, dict):
                selection["choices"] = [{**c, "id": f"twin-{c['id']}",
                                         "properties": {"displayName": f"Twin {c['properties']['displayName']}"}}
                                        for c in selection["choices"]]
    raw = []
    for i, held in enumerate(files):
        f = {k: v for k, v in held.items() if not k.startswith("_pipeshub")}
        for label in f["labelInfo"]["labels"]:
            for field_id in list(label["fields"]):
                if ref(label["id"], field_id) in field_ids:
                    if i == 0:
                        del label["fields"][field_id]
                    else:
                        label["fields"][field_id] = _other(label["fields"][field_id])
        raw.append(f)
    return definitions, files_for(definitions, raw)
