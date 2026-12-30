"""The kit stores a value that cannot be read whole as the unreadable marker, never as the part that was read and never
by leaving the key out (which reads as empty)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.core.attributes.kit import AttributeKit
from app.connectors.core.attributes.source import AttributeSource, FieldSpec, Unreadable
from app.connectors.sources.github import issue_labels
from app.modules.attributes.claims import MAX_STORED_VALUES, unreadable
from app.modules.attributes.definition import AttributeType, Cardinality

if TYPE_CHECKING:
    from collections.abc import Mapping

GROUP = {"object": "group", "id": "g-1"}


class _People(AttributeSource):
    """A source whose list items are accounts, with a group the stored form cannot hold, and whose payload marks a
    field it returned only in part."""

    log_name = "people"
    record_audiences = frozenset({"reader"})

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec:
        return FieldSpec(field_id=raw["id"], label=raw["id"], type=AttributeType.KEYWORD,
                         audiences=self.record_audiences, cardinality=Cardinality(raw.get("cardinality", "many")))

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        if isinstance(raw, dict):
            if raw.get("object") == "group":
                return Unreadable.GROUP
            return raw.get("id")
        return raw

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        return {k: Unreadable.CUT if isinstance(v, dict) and v.get("has_more") else v for k, v in record.items()}


def _values(record: dict[str, Any], *fields: dict[str, Any]) -> dict[str, Any]:
    kit = AttributeKit(_People(), "c-1", "PEOPLE")
    found = kit.definitions(list(fields) or [{"id": "f"}])
    return kit.values(record, found.fetched)


@pytest.mark.parametrize(("raw", "expected"), [
    ([{"id": "a"}, None, "", {"id": "b"}], ["a", "b"]),  # an empty item holds nothing
    ([{"id": "a"}, {"name": "no id"}], unreadable(Unreadable.READ_FAILED)),  # an item that could not be read
    ([{"id": "a"}, GROUP], unreadable(Unreadable.GROUP)),  # the source refused an item
    ([{"id": "a"}, {"id": {"nested": 1}}], unreadable(Unreadable.READ_FAILED)),  # not a scalar
    ({"has_more": True}, unreadable(Unreadable.CUT)),  # the payload holds the list only in part
    ([None, ""], None),  # nothing at all: left out
    ([], None),
])
def test_a_list_is_stored_whole_or_as_the_marker(raw: object, expected: object) -> None:
    out = _values({"f": raw})
    assert out.get("c-1/f") == expected
    assert ("c-1/f" in out) is (expected is not None)


def test_a_list_past_the_stored_bound_is_the_marker_never_its_first_part() -> None:
    at = [{"id": f"u{i}"} for i in range(MAX_STORED_VALUES)]
    assert _values({"f": at})["c-1/f"] == [f"u{i}" for i in range(MAX_STORED_VALUES)]
    assert _values({"f": [*at, {"id": "one more"}]})["c-1/f"] == unreadable(Unreadable.OVER_CAP)


@pytest.mark.parametrize(("raw", "expected"), [
    ({"id": "a"}, "a"),
    ({"name": "no id"}, None),  # a whole value the mapper reads as None holds nothing
    ({"id": ["not", "a", "scalar"]}, unreadable(Unreadable.READ_FAILED)),
    (GROUP, unreadable(Unreadable.GROUP)),
    ({"has_more": True}, unreadable(Unreadable.CUT)),
    ("", None),
    (None, None),
])
def test_a_single_value_the_source_holds_but_that_cannot_be_read_is_the_marker(raw: object, expected: object) -> None:
    out = _values({"f": raw}, {"id": "f", "cardinality": "one"})
    assert out.get("c-1/f") == expected


def test_a_github_label_given_as_a_bare_name_makes_the_labels_unknown_not_one_fewer() -> None:
    # The issue schema allows a label as its name alone; a name is not the option id the attribute stores, so the
    # issue's labels cannot be read whole. The connector already skips such an issue (``labels_readable``); the kit
    # holds the same line for any caller.
    kit = issue_labels.attribute_kit_for("gh-1", "GITHUB")
    found = kit.definitions([{"repository_id": 7, "full_name": "o/r", "labels": [{"id": 1, "name": "bug"}],
                              "shown_to_every_reader": True}])
    record = issue_labels.issue_record(7, {"labels": [{"id": 1, "name": "bug"}, "wontfix"]})
    assert kit.values(record, found.fetched) == {"gh-1/labels:7": unreadable(Unreadable.READ_FAILED)}
    whole = issue_labels.issue_record(7, {"labels": [{"id": 1, "name": "bug"}]})
    assert kit.values(whole, found.fetched) == {"gh-1/labels:7": ["1"]}
