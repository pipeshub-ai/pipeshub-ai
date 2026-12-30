"""Keys the kit builds. They are stored with every value, so no change here may alter one already written."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.core.attributes.kit import AttributeKit, field_ref, source_field_id
from app.connectors.core.attributes.source import AttributeSource, FieldSpec
from app.connectors.sources.atlassian.jira.custom_attributes import (
    attribute_kit_for,
)
from app.modules.attributes import keys
from app.modules.attributes.definition import AttributeType

if TYPE_CHECKING:
    from collections.abc import Mapping


class _Kinds(AttributeSource):
    log_name = "kinds"
    record_audiences = frozenset({"reader"})

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec:
        return FieldSpec(field_id=raw["id"], label=raw["id"], type=AttributeType.KEYWORD,
                         audiences=self.record_audiences, kind=raw.get("kind", ""))

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        return raw


@pytest.mark.parametrize(("field", "key"), [
    ({"id": "customfield_10010"}, "c-1/customfield_10010"),
    ({"id": "a:b/c d"}, "c-1/a%3Ab%2Fc%20d"),
    ({"id": "9f1c-77", "kind": "labelgroup"}, "c-1/labelgroup:9f1c-77"),
    ({"id": "a:b", "kind": "labelgroup"}, "c-1/labelgroup:a%3Ab"),
    ({"id": "tier", "kind": "customer"}, "c-1/customer:tier"),
])
def test_a_fields_key_its_id_and_its_value(field: dict[str, str], key: str) -> None:
    kit = AttributeKit(_Kinds(), "c-1", "KINDS")
    found = kit.definitions([field])
    (definition,) = found.definitions
    assert definition.key == key and keys.is_well_formed(key)
    assert source_field_id(definition) == field["id"]
    assert kit.values({field["id"]: "x"}, found.fetched) == {key: "x"}


def test_jira_keys_are_the_field_id_alone() -> None:
    fields = [{"id": f"customfield_{n}", "name": f"Field {n}", "custom": True, "schema": {"type": "string",
               "custom": "com.atlassian.jira.plugin.system.customfieldtypes:textfield", "customId": n}} for n in (10010, 7)]
    found = attribute_kit_for("jira-1", "JIRA").definitions(fields)
    assert {d.key for d in found.definitions} == {"jira-1/customfield_10010", "jira-1/customfield_7"}


class _PerKind(_Kinds):
    field_ids_per_kind = True

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        return {field_ref(record["kind"], fid): value for fid, value in record["values"].items()}


def test_a_field_id_repeated_across_kinds_is_two_fields_with_their_own_values() -> None:
    kit = AttributeKit(_PerKind(), "conn-1", "TEST")
    found = kit.definitions([{"id": "title", "kind": "ds:a"}, {"id": "title", "kind": "ds-b"}])
    assert [d.key for d in found.definitions] == ["conn-1/ds%3Aa:title", "conn-1/ds-b:title"]
    assert set(found.fetched) == {"ds%3Aa:title", "ds-b:title"}
    assert kit.values({"kind": "ds-b", "values": {"title": "x"}}, found.fetched) == {"conn-1/ds-b:title": "x"}
    assert kit.values({"kind": "ds:a", "values": {"title": "y"}}, found.fetched) == {"conn-1/ds%3Aa:title": "y"}


def test_a_source_with_unique_ids_keeps_naming_fields_by_id() -> None:
    found = AttributeKit(_Kinds(), "conn-1", "TEST").definitions([{"id": "7", "kind": "labelgroup"}])
    assert set(found.fetched) == {"7"} and [d.key for d in found.definitions] == ["conn-1/labelgroup:7"]


def test_a_source_whose_ids_repeat_across_kinds_refuses_a_field_with_no_kind() -> None:
    """Without its kind, such a field's id names nothing on its own: two of them would share one key."""
    found = AttributeKit(_PerKind(), "conn-1", "TEST").definitions(
        [{"id": "title"}, {"id": "title"}, {"id": "title", "kind": "ds-b"}])
    assert [d.key for d in found.definitions] == ["conn-1/ds-b:title"]
    assert found.refused == 2 and set(found.fetched) == {"ds-b:title"}
