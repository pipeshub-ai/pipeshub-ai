"""The table of which record types can hold a list field or a state category, held against what the record models store:
a type said to carry a field has a model that stores it, and one said never to has no property that looks like it."""

from __future__ import annotations

import inspect
import re

import pytest

from app.config.constants.arangodb import RECORD_TYPE_COLLECTION_MAPPING
from app.models.entities import Record, RecordType
from app.modules.retrieval.carried_fields import CARRIED_FIELDS, Carries, carries
from app.modules.retrieval.record_fields import FIELDS, INTERNAL_FIELDS, LIST_FIELDS, Store
from app.services.graph_db.common.typed_record import _BY_COLLECTION

# A mail's own lists (its recipients) are read from its Mail node, which says itself whether they are stored.
NAMES = (*(n for n in LIST_FIELDS if FIELDS[n].store is not Store.MAIL), "state_category")
PAIRS = [(t.value, name) for t in RecordType for name in NAMES]

# Parts of a property's name that say it may be the field under another name.
LOOKS_LIKE = {
    "labels": ("label", "tag"),
    "component": ("component",),
    "release": ("version", "release"),
    "iteration": ("sprint", "iteration", "cycle"),
    "state_category": ("status", "state", "stage", "resolution", "closed"),
}
# Stored properties that look like a field of a type said never to carry it, and are not one.
NOT_THE_FIELD = {
    "etag": "the source's change mark of a file",
    "ctag": "the source's change mark of a file's content",
    "version": "how often the record was written",
    "versions": "the stored contents of an artifact, one entry each",
    "indexingStatus": "how far indexing got",
    "extractionStatus": "how far classification got",
    "parsingStatus": "how far parsing got",
    "conversionProbability": "how likely a deal is won",
    "lifecycleStatus": "whether an artifact is a draft or published",
}


def model_of(record_type: str) -> type[Record]:
    """The model the stores read a record of this type as; the plain record for a type with no node of its own."""
    return _BY_COLLECTION.get(RECORD_TYPE_COLLECTION_MAPPING.get(record_type, ""), Record)


def stored_properties(record_type: str) -> set[str]:
    """Every property the model of this type may write, on the record and on its type node; read from the model's
    source, so one written only when it is set is here too."""
    model = model_of(record_type)
    writers = [getattr(model, name) for name in dir(model) if name.startswith("to_arango")]
    return {name for writer in writers for name in re.findall(r'"(\w+)"\s*:', inspect.getsource(writer))}


def test_the_table_speaks_of_every_record_type_and_of_every_field_that_may_be_unknown_on_any_record() -> None:
    assert set(CARRIED_FIELDS) == {t.value for t in RecordType}
    assert all(set(fields) == set(NAMES) for fields in CARRIED_FIELDS.values())
    assert set(LOOKS_LIKE) == set(NAMES)
    assert all(carries(name, {"recordType": "FILE"}) is Carries.NEVER for name, spec in INTERNAL_FIELDS.items() if spec.multi)
    assert carries("status", {"recordType": "FILE"}) is None


@pytest.mark.parametrize(("record_type", "name"), PAIRS)
def test_the_table_agrees_with_what_the_model_of_the_type_stores(record_type: str, name: str) -> None:
    stored = stored_properties(record_type)
    assert {"recordType", "indexingStatus"} <= stored
    said = CARRIED_FIELDS[record_type][name]
    if said is Carries.YES:
        assert FIELDS[name].property in stored
    like = {p for p in stored if any(part in p.lower() for part in LOOKS_LIKE[name])} - set(NOT_THE_FIELD)
    if said is Carries.NEVER:
        assert not like
    if said is Carries.UNDECIDED and record_type != "OTHERS":
        assert like


def test_a_model_of_its_own_is_read_for_the_types_that_store_something_like_a_field() -> None:
    like = {"MAIL": "labelIds", "GROUP_MAIL": "labelIds", "COMMENT": "resolutionStatus", "INLINE_COMMENT": "resolutionStatus",
            "DEAL": "isClosed", "PULL_REQUEST": "labels", "ARTIFACT": "lifecycleStatus", "TASK": "iterations"}
    assert all(name in stored_properties(record_type) for record_type, name in like.items())
    assert not set(like.values()) & stored_properties("OTHERS")


@pytest.mark.parametrize(("node", "name", "said"), [
    ("ticket", "labels", Carries.YES), ("ticket", "iteration", Carries.YES), ("ticket", "state_category", Carries.YES),
    ("project", "state_category", Carries.YES), ("pullRequest", "state_category", Carries.YES),
    ("pullRequest", "labels", Carries.YES), ("pullRequest", "component", Carries.NEVER),
    ("project", "labels", Carries.NEVER), ("deal", "state_category", Carries.NEVER),
])
def test_a_record_that_holds_the_node_carries_its_fields_whatever_its_type(node: str, name: str, said: Carries) -> None:
    assert carries(name, {"recordType": "FILE", node: {"status": "x"}}) is said


@pytest.mark.parametrize("row", [{}, {"recordType": None}, {"recordType": "NEW_TYPE"}])
def test_a_record_without_a_type_or_with_one_not_listed_is_undecided(row: dict) -> None:
    assert {carries(name, row) for name in NAMES} == {Carries.UNDECIDED}
