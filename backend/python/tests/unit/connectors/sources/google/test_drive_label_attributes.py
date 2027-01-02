"""Drive labels as catalog attributes: keys, types, visibility, and values from the listing's own ``labelInfo``, with a
field its listing did not ask for or its reader may not read kept unknown, never empty."""

from __future__ import annotations

import copy

import pytest

from app.connectors.sources.google.common import drive_label_attributes as dla
from app.modules.attributes.claims import is_unreadable
from app.modules.attributes.definition import (
    AttributeType,
    Cardinality,
    DefinitionStatus,
    Visibility,
)
from app.modules.retrieval.attribute_key_scope import in_key_scope
from tests.unit.connectors.attributes import drive_labels_world as world

CONN = "drive-1"
KIT = dla.attribute_kit_for(CONN, "DRIVE WORKSPACE")
FOUND = KIT.definitions(world.DEFINITIONS)
BY_REF = dict(FOUND.fetched)


def _key(label: str, field: str) -> str:
    return f"{CONN}/{world.ref(label, field)}"


def _values(file_index: int) -> dict:
    return KIT.values(world.FILES[file_index], FOUND.fetched)


def test_each_live_field_is_one_key_under_its_label() -> None:
    keys = {d.key for d in FOUND.definitions}
    assert keys == {f"{CONN}/{r}" for r in world.ATTRIBUTE_IDS}
    # One field id on two labels is two keys.
    assert _key(world.CONTRACT, "f1") in keys and _key(world.REVIEW, "f1") in keys
    # A deleted field, a draft label and a deleted label add none.
    assert not {_key(world.CONTRACT, "f8"), _key(world.DRAFT, "d1"), _key(world.GONE, "g1")} & keys


@pytest.mark.parametrize(("label", "field", "kind", "cardinality"), [
    (world.CONTRACT, "f1", AttributeType.ENUM, Cardinality.ONE),
    (world.CONTRACT, "f2", AttributeType.ENUM, Cardinality.MANY),
    (world.CONTRACT, "f3", AttributeType.NUMBER, Cardinality.ONE),
    (world.CONTRACT, "f4", AttributeType.DATE, Cardinality.ONE),
    (world.CONTRACT, "f5", AttributeType.KEYWORD, Cardinality.ONE),
    (world.CONTRACT, "f6", AttributeType.PERSON, Cardinality.ONE),
    (world.REVIEW, "f1", AttributeType.NUMBER, Cardinality.ONE),
    (world.REVIEW, "f2", AttributeType.PERSON, Cardinality.MANY),
])
def test_each_field_type_maps_to_its_attribute_type(label: str, field: str, kind: AttributeType,
                                                    cardinality: Cardinality) -> None:
    d = BY_REF[world.ref(label, field)]
    assert (d.type, d.cardinality) == (kind, cardinality)


def test_a_field_is_named_with_its_label_and_found_by_its_own_name_too() -> None:
    d = BY_REF[world.ref(world.CONTRACT, "f1")]
    assert d.label == "Contract: Stage"
    assert "Stage" in d.aliases
    assert d.enum_values == (("c-draft", "Draft"), ("c-signed", "Signed"))


def test_a_disabled_field_stays_and_is_deprecated() -> None:
    assert BY_REF[world.ref(world.CONTRACT, "f7")].status is DefinitionStatus.DEPRECATED
    assert BY_REF[world.ref(world.CONTRACT, "f1")].status is DefinitionStatus.ACTIVE


def test_every_label_field_is_restricted() -> None:
    assert {d.visibility for d in FOUND.definitions} == {Visibility.RESTRICTED}


def test_a_file_holds_its_values_in_their_stored_forms() -> None:
    assert _values(0) == {
        _key(world.CONTRACT, "f1"): "c-signed",
        _key(world.CONTRACT, "f2"): ["r-eu", "r-us"],
        _key(world.CONTRACT, "f3"): 120000,
        _key(world.CONTRACT, "f4"): "2026-03-01",
        _key(world.CONTRACT, "f5"): "Example Corp",
        _key(world.CONTRACT, "f6"): "u:0111",
        _key(world.CONTRACT, "f7"): "LEGACY-9",
        _key(world.REVIEW, "f1"): 4,
        _key(world.REVIEW, "f2"): ["u:0222", "u:0333"],
    }


def test_a_list_field_with_one_value_is_still_a_list_and_a_retired_choice_keeps_its_id() -> None:
    values = _values(1)
    assert values[_key(world.CONTRACT, "f2")] == ["r-eu"]
    assert values[_key(world.CONTRACT, "f1")] == "c-removed"


def test_a_field_asked_for_and_readable_that_the_file_lacks_is_no_value_and_an_unreadable_label_is_unknown() -> None:
    values = _values(2)
    # The Contract fields were asked for and may be read: not on the file, so none is stored (no value).
    assert set(values) == {_key(world.REVIEW, "f1"), _key(world.REVIEW, "f2")}
    assert all(is_unreadable(v) for v in values.values())


def test_a_listing_that_did_not_name_the_fields_leaves_every_field_unknown() -> None:
    bare = {k: v for k, v in world.FILES[2].items() if not k.startswith("_pipeshub")}
    values = KIT.values(bare, FOUND.fetched)
    assert set(values) == {f"{CONN}/{r}" for r in world.ATTRIBUTE_IDS}
    assert all(is_unreadable(v) for v in values.values())


def test_a_one_valued_field_with_two_values_or_a_new_value_type_is_unknown() -> None:
    f = copy.deepcopy(world.FILES[0])
    contract = next(lbl for lbl in f["labelInfo"]["labels"] if lbl["id"] == world.CONTRACT)
    contract["fields"]["f1"] = {"valueType": "selection", "selection": ["c-draft", "c-signed"]}
    contract["fields"]["f5"] = {"valueType": "richText", "richText": ["x"]}
    contract["fields"]["f3"] = {"valueType": "integer", "integer": ["not a number"]}
    contract["fields"]["f6"] = {"valueType": "user", "user": [{"displayName": "No id"}]}
    values = KIT.values(f, FOUND.fetched)
    for field in ("f1", "f3", "f5", "f6"):
        assert is_unreadable(values[_key(world.CONTRACT, field)]), field


def test_an_unreadable_label_answer_refuses_the_pass() -> None:
    with pytest.raises(dla.MalformedLabels):
        dla.label_definitions([*world.LABELS, {"id": "x", "fields": "nope"}])
    with pytest.raises(dla.MalformedLabels):
        dla.label_definitions([{"fields": []}])


def test_a_reader_reads_only_the_labels_and_fields_it_may() -> None:
    labels = copy.deepcopy(world.LABELS[:2])
    labels[1]["appliedCapabilities"] = {"canRead": False}
    labels[0]["fields"][1]["appliedCapabilities"] = {}
    readable = dla.readable_fields(labels)
    assert world.ref(world.CONTRACT, "f1") in readable
    assert world.ref(world.CONTRACT, "f2") not in readable
    assert not any(r.startswith(world.REVIEW) for r in readable)


def test_include_labels_names_each_fetched_label_once() -> None:
    assert dla.label_ids(FOUND.fetched) == [world.CONTRACT, world.REVIEW]


@pytest.mark.parametrize("connector", ["DRIVE", "DRIVE WORKSPACE"])
def test_a_label_key_applies_to_every_file_of_its_connector_and_nothing_else(connector: str) -> None:
    key = _key(world.CONTRACT, "f1")
    assert in_key_scope(connector, key, {"recordType": "FILE"})
    assert not in_key_scope(connector, key, {"recordType": "COMMENT"})


@pytest.mark.parametrize("label_info", [{"labels": "nope"}, {"labels": None}, "nope", None])
def test_a_label_info_that_is_not_a_list_of_labels_leaves_every_readable_field_unknown(label_info: object) -> None:
    f = copy.deepcopy(world.FILES[0])
    if label_info is None:
        del f["labelInfo"]
    else:
        f["labelInfo"] = label_info
    values = KIT.values(f, FOUND.fetched)
    assert set(values) == {f"{CONN}/{r}" for r in world.ATTRIBUTE_IDS}
    assert all(is_unreadable(v) for v in values.values())


def test_a_label_whose_fields_are_not_a_map_leaves_its_own_fields_unknown() -> None:
    f = copy.deepcopy(world.FILES[0])
    review = next(lbl for lbl in f["labelInfo"]["labels"] if lbl["id"] == world.REVIEW)
    review["fields"] = ["not", "a", "map"]
    values = KIT.values(f, FOUND.fetched)
    assert values[_key(world.CONTRACT, "f1")] == "c-signed"
    assert is_unreadable(values[_key(world.REVIEW, "f1")]) and is_unreadable(values[_key(world.REVIEW, "f2")])


def test_a_label_without_an_id_leaves_every_field_no_other_label_gave_unknown() -> None:
    f = copy.deepcopy(world.FILES[1])
    f["labelInfo"]["labels"].append({"kind": "drive#label", "fields": {"f1": {"valueType": "integer", "integer": ["1"]}}})
    values = KIT.values(f, FOUND.fetched)
    assert values[_key(world.CONTRACT, "f1")] == "c-removed"
    # Contract's unlisted fields and every Review field may be on the label whose id was not read.
    assert is_unreadable(values[_key(world.CONTRACT, "f3")])
    assert is_unreadable(values[_key(world.REVIEW, "f1")])


def _without_lifecycle(index: int | None) -> list[dict]:
    labels = copy.deepcopy(world.LABELS)
    if index is None:
        del labels[0]["lifecycle"]
    else:
        del labels[0]["fields"][index]["lifecycle"]
    return labels


@pytest.mark.parametrize("field_index", [None, 0])
def test_a_label_or_field_whose_state_was_not_read_refuses_the_pass(field_index: int | None) -> None:
    with pytest.raises(dla.MalformedLabels):
        dla.label_definitions(_without_lifecycle(field_index))


def test_a_field_item_without_a_state_is_no_attribute() -> None:
    item = {k: v for k, v in world.DEFINITIONS[0].items() if k != "lifecycle"}
    assert dla.SOURCE.field_spec(item) is None
    assert dla.SOURCE.field_spec({**world.DEFINITIONS[0], "label_state": ""}) is None
