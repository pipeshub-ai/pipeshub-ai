"""A domain pack's aliases reach the record query after the core's own names:
a pack alias resolves a field or record type the core does not name, a core
name or alias always keeps its meaning, an alias two packs claim is used by
neither, and a core alias added later overrides the pack's without taking the
pack down."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.modules.record_index import packs
from app.modules.record_index.pack_api import DOMAIN_PACK_CONTRACT_VERSION
from app.modules.retrieval import record_fields
from app.modules.retrieval.record_fields import canonical_field, canonical_record_type
from app.modules.retrieval.record_query.model import RecordQuery

if TYPE_CHECKING:
    from collections.abc import Mapping


class AliasPack:
    contract_version = DOMAIN_PACK_CONTRACT_VERSION

    def __init__(self, name: str, fields: Mapping[str, str], record_types: Mapping[str, str] | None = None) -> None:
        self.name = name
        self._fields = dict(fields)
        self._record_types = dict(record_types or {})

    def attributes(self, org_id: str) -> list:
        return []

    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list:
        return []

    def resolvers(self) -> dict:
        return {}

    def field_aliases(self) -> dict[str, str]:
        return self._fields

    def record_type_aliases(self) -> dict[str, str]:
        return self._record_types


def _install(monkeypatch: pytest.MonkeyPatch, *pack: AliasPack) -> packs.PackRegistry:
    registry = packs.PackRegistry()
    for p in pack:
        registry.register(p)
    monkeypatch.setitem(packs._loaded, "packs", registry)
    return registry


def test_without_packs_only_the_core_names_resolve() -> None:
    assert canonical_field("sprint") == "iteration"
    with pytest.raises(ValueError, match="unknown field 'urgency'"):
        canonical_field("urgency")
    assert canonical_record_type("issue") == "TICKET"
    assert canonical_record_type("matter") == "MATTER"


def test_a_pack_alias_resolves_after_the_core_names(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, AliasPack("support_desk", {"urgency": "priority", "days_to_close": "resolution_days"},
                                    {"MATTER": "CASE"}))

    assert canonical_field("Urgency") == "priority" and canonical_field("days_to_close") == "resolution_days"
    assert canonical_record_type("matter") == "CASE"
    query = RecordQuery.model_validate({
        "where": [{"field": "urgency", "in": ["high"]}, {"field": "record_type", "in": ["matter"]}],
        "aggregate": {"op": "avg", "field": "days_to_close"},
    })
    assert [c.field for c in query.where] == ["priority", "record_type"]
    assert query.where[1].in_ == ["CASE"] and query.aggregate.field == "resolution_days"


def test_a_core_name_or_alias_keeps_its_meaning(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _install(monkeypatch, AliasPack("support_desk", {"sprint": "priority", "urgency": "priority"},
                                               {"ISSUE": "CASE"}))

    assert canonical_field("sprint") == "iteration" and canonical_record_type("issue") == "TICKET"
    assert canonical_field("urgency") == "priority"
    assert [p.name for p in registry.packs()] == ["support_desk"]


def test_an_alias_two_packs_claim_is_used_by_neither(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, AliasPack("first", {"urgency": "priority"}), AliasPack("second", {"urgency": "status"}))

    with pytest.raises(ValueError, match="unknown field 'urgency'"):
        canonical_field("urgency")


def test_a_later_core_alias_overrides_the_pack_alias_of_the_same_name(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _install(monkeypatch, AliasPack("support_desk",
                                               {"urgency": "priority", "days_to_close": "resolution_days"}))
    monkeypatch.setitem(record_fields.FIELD_ALIASES, "urgency", "status")

    assert canonical_field("urgency") == "status"
    assert canonical_field("days_to_close") == "resolution_days"
    assert [p.name for p in registry.packs()] == ["support_desk"]
