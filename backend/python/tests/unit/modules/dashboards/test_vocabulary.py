"""The contract's word lists are the record query's own: one list each, held equal here."""

from __future__ import annotations

import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.modules.dashboards.contract import FIXED_VALUES
from app.modules.dashboards.generated import enums
from app.modules.retrieval.record_fields import (
    CHAT_FIELDS,
    FIELD_ALIASES,
    FIELDS,
    RECORD_TYPE_ALIASES,
    ROLE_ALIASES,
    ROLE_EDGES,
    FieldKind,
    canonical_field,
    canonical_record_type,
    canonical_role,
)
from app.modules.retrieval.record_query.model import (
    BUILTIN_AGGREGATES,
    BUILTIN_CONDITION_KEYS,
)
from app.modules.retrieval.record_types import RECORD_TYPES

DASHBOARDS = Path(__file__).resolve().parents[6] / "contracts" / "dashboards"


def _named(*kinds: FieldKind) -> set[str]:
    return {name for name, field in FIELDS.items() if field.kind in kinds}


def test_every_field_is_in_the_list_of_its_kind() -> None:
    assert set(enums.DATE_FIELDS) == _named(FieldKind.DATE)
    # Two currencies compare and add up wrongly; a file's facts are not offered to a definition yet.
    assert set(enums.NUMBER_FIELDS) == _named(FieldKind.NUMBER) - {"amount", "size_bytes"}
    # No source writes content_state yet: a condition on it could judge no record.
    # A mail's own fields: no index reader serves them yet, and no writer stores them.
    mail = {"subject", "sender_address", "sender_domain", "recipient_address", "recipient_domain", "has_attachment", "thread",
            "is_read", "flag_status", "importance"}
    # A file's facts and a chat record's own fields are not offered to a definition yet.
    assert set(enums.FREE_FIELDS) | set(enums.FIXED_FIELDS) == _named(FieldKind.VALUE, FieldKind.TEXT) - {
        "content_state", "extension", "mime_type", "is_folder", *mail, *CHAT_FIELDS}
    assert not set(enums.FREE_FIELDS) & set(enums.FIXED_FIELDS)
    # What is left names something by key, or is refused by name.
    left = set(FIELDS) - {*enums.DATE_FIELDS, *enums.NUMBER_FIELDS, *enums.FREE_FIELDS, *enums.FIXED_FIELDS}
    assert left == {"person", "container", "parent", "organization", "linked_to", "amount", "content_state", "extension",
                    "size_bytes", "mime_type", "is_folder", *mail, *CHAT_FIELDS}
    assert left <= {*enums.KEY_CONDITIONS, *enums.NOT_OFFERED}


def test_the_days_of_the_calendar_are_the_record_querys() -> None:
    assert set(enums.CALENDAR_DATE_FIELDS) == {name for name, field in FIELDS.items() if field.calendar_dates}
    assert sorted((*enums.CALENDAR_DATE_FIELDS, *enums.MOMENT_FIELDS)) == sorted(enums.DATE_FIELDS)


def _part_names(node: object) -> set[str]:
    if isinstance(node, list):
        return {name for item in node for name in _part_names(item)}
    if not isinstance(node, dict):
        return set()
    return {*node.get("properties", {}), *(name for key, item in node.items() if key != "examples" for name in _part_names(item))}


def test_the_part_names_are_the_parts_of_the_schemas() -> None:
    schemas = [json.loads(path.read_text(encoding="utf-8")) for path in DASHBOARDS.glob("*.schema.json")]
    assert set(enums.PART_NAMES) == _part_names(schemas)


def test_a_field_with_a_closed_list_has_the_record_querys_values() -> None:
    declared = {name: field.values for name, field in FIELDS.items() if field.values and name not in enums.NOT_OFFERED}
    assert {**declared, "record_type": tuple(RECORD_TYPES)} == FIXED_VALUES


def test_the_table_of_fixed_values_is_the_schemas() -> None:
    # Python would refuse every value of a field left out of the table, and Node take it as the author's own word.
    words = json.loads((DASHBOARDS / "vocabulary.schema.json").read_text(encoding="utf-8"))["$defs"]
    conditions = json.loads((DASHBOARDS / "conditions.schema.json").read_text(encoding="utf-8"))["$defs"]
    parts = [definition["properties"] for definition in conditions.values() if "const" in definition.get("properties", {}).get("field", {})]
    schema = {part["field"]["const"]: tuple(words[part["in"]["items"]["$ref"].rpartition("/")[2]]["enum"]) for part in parts}
    assert schema == FIXED_VALUES
    assert set(schema) == set(enums.FIXED_FIELDS)


def test_the_roles_are_the_record_querys() -> None:
    assert enums.PERSON_ROLES == tuple(ROLE_EDGES)


def test_the_aliases_are_the_record_querys_and_lead_to_a_word() -> None:
    expected = {
        *(f"field:{a}:{b}" for a, b in FIELD_ALIASES.items()),
        *(f"role:{a}:{b}" for a, b in ROLE_ALIASES.items()),
        *(f"record_type:{a}:{b}" for a, b in RECORD_TYPE_ALIASES.items()),
    }
    assert set(enums.ALIASES) == expected


def test_the_record_query_reads_every_word_as_itself() -> None:
    fields = [*enums.DATE_FIELDS, *enums.NUMBER_FIELDS, *enums.FREE_FIELDS, *enums.FIXED_FIELDS]
    assert [canonical_field(name) for name in fields] == fields
    assert [canonical_role(role) for role in enums.PERSON_ROLES] == list(enums.PERSON_ROLES)
    assert [canonical_record_type(kind) for kind in enums.RECORD_TYPES] == list(enums.RECORD_TYPES)


def test_every_condition_of_the_record_query_is_offered_or_refused_by_name() -> None:
    offered = {"field", "all_of", "any_of", "not", *enums.KEY_CONDITIONS}
    assert BUILTIN_CONDITION_KEYS <= offered | set(enums.NOT_OFFERED)
    assert not offered & set(enums.NOT_OFFERED)


def test_a_measure_is_one_the_record_query_computes() -> None:
    assert set(enums.MEASURE_OPS) == set(BUILTIN_AGGREGATES) - {"count"}


@pytest.mark.parametrize("zone", enums.TIME_ZONES)
def test_every_zone_of_the_list_can_be_computed_with(zone: str) -> None:
    assert ZoneInfo(zone).key == zone
