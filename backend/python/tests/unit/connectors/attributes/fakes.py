"""A minimal help-desk adapter that passes the conformance suite, and broken ones that each fail one check.

The fake's source has two audiences, like a help desk: staff and the end users who filed the ticket. A field is shown
to end users only when ``visible_in_portal`` is true; a field that does not say is read as hidden from them.
"""

from __future__ import annotations

import copy
import socket
from typing import Any

from app.connectors.core.attributes.source import (
    AttributeSource,
    FieldSpec,
    ProposedMapping,
)
from app.modules.attributes import source_refs
from app.modules.attributes.definition import AttributeType, Cardinality
from tests.unit.connectors.attributes.conformance import ConformanceCase, World

STAFF = "staff"
END_USER = "end_user"

_TYPES = {
    "tagger": (AttributeType.KEYWORD, Cardinality.ONE),
    "multiselect": (AttributeType.KEYWORD, Cardinality.MANY),
    "integer": (AttributeType.NUMBER, Cardinality.ONE),
    "decimal": (AttributeType.NUMBER, Cardinality.ONE),
    "checkbox": (AttributeType.BOOL, Cardinality.ONE),
    "date": (AttributeType.DATE, Cardinality.ONE),
    "text": (AttributeType.KEYWORD, Cardinality.ONE),
    "people": (AttributeType.PERSON, Cardinality.MANY),
    "lookup": (AttributeType.REFERENCE, Cardinality.MANY),
}


class FakeTicketsSource(AttributeSource):
    log_name = "fake_tickets"
    record_audiences = frozenset({STAFF, END_USER})
    proposed_mappings = (ProposedMapping("101", "region"),)

    def audiences(self, raw: dict[str, Any]) -> frozenset[str] | None:
        portal = raw.get("visible_in_portal")
        if portal is True:
            return frozenset({STAFF, END_USER})
        if portal is False:
            return frozenset({STAFF})
        return None

    def field_id(self, raw: dict[str, Any]) -> str:
        return str(raw.get("id") or "")

    def field_spec(self, raw: dict[str, Any]) -> FieldSpec | None:
        kind = _TYPES.get(str(raw.get("type") or ""))
        if kind is None or not raw.get("active", True):
            return None
        return FieldSpec(field_id=self.field_id(raw), label=str(raw.get("title") or "").strip(), type=kind[0],
                         cardinality=kind[1], audiences=self.audiences(raw),
                         aliases=tuple(str(o["name"]) for o in raw.get("custom_field_options") or ()))

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        # A people field holds the source's accounts, a lookup field the tickets it points at: both in their stored form.
        if isinstance(raw, dict) and raw.get("user_id"):
            return source_refs.account(str(raw["user_id"]))
        if isinstance(raw, dict) and raw.get("ticket_id"):
            return source_refs.record(str(raw["ticket_id"]))
        return raw

    def field_order(self, field_id: str) -> tuple[Any, ...]:
        return (int(field_id), field_id) if field_id.isdigit() else (2**63, field_id)

    def record_fields(self, record: dict[str, Any]) -> dict[str, Any]:
        return {str(f.get("id")): f.get("value") for f in record.get("custom_fields") or () if isinstance(f, dict)}


DEFINITIONS = [
    {"id": 104, "title": "Tier", "type": "integer", "visible_in_portal": True},
    {"id": 101, "title": "Region", "type": "tagger", "visible_in_portal": True,
     "custom_field_options": [{"id": 1, "name": "EMEA", "value": "emea"}, {"id": 2, "name": "APAC", "value": "apac"}]},
    {"id": 102, "title": "Escalation reason", "type": "tagger", "visible_in_portal": False,
     "custom_field_options": [{"id": 3, "name": "Legal hold", "value": "legal_hold"}]},
    {"id": 103, "title": "Churn risk", "type": "checkbox"},
    {"id": 105, "title": "Products", "type": "multiselect", "visible_in_portal": True,
     "custom_field_options": [{"id": 4, "name": "Web", "value": "web"}, {"id": 5, "name": "Mobile", "value": "mobile"}]},
    {"id": 106, "title": "Renewal date", "type": "date", "visible_in_portal": True},
    {"id": 107, "title": "Internal notes", "type": "textarea", "visible_in_portal": False},
    {"id": 108, "title": "Old field", "type": "tagger", "visible_in_portal": True, "active": False},
    {"id": 109, "title": "Account code", "type": "text", "visible_in_portal": False},
    {"id": 110, "title": "Collaborators", "type": "people", "visible_in_portal": True},
    {"id": 111, "title": "Related tickets", "type": "lookup", "visible_in_portal": True},
    {"id": 112, "title": "Approvers", "type": "people", "visible_in_portal": False},
]
ATTRIBUTE_IDS = frozenset({"101", "102", "103", "104", "105", "106", "109", "110", "111", "112"})
HIDDEN_FROM_END_USERS = frozenset({"102", "103", "109", "112"})

RECORDS = [
    {"id": 1, "custom_fields": [
        {"id": 101, "value": "emea"}, {"id": 102, "value": "legal_hold"}, {"id": 103, "value": True},
        {"id": 104, "value": 3}, {"id": 105, "value": ["web", "", None, "mobile"]}, {"id": 106, "value": "2027-01-31"},
        {"id": 107, "value": "long text"}, {"id": 109, "value": "AC-1"},
        {"id": 110, "value": [{"user_id": "agent-7"}, {"user_id": "bot-1"}]}, {"id": 111, "value": [{"ticket_id": "2"}]},
        {"id": 112, "value": [{"user_id": "lead-3"}]}]},
    {"id": 2, "custom_fields": [
        {"id": 101, "value": "apac"}, {"id": 102, "value": None}, {"id": 103, "value": False},
        {"id": 104, "value": ""}, {"id": 105, "value": []}, {"id": 109, "value": "AC-2"},
        {"id": 110, "value": []}, {"id": 111, "value": [{"ticket_id": "1"}, {"ticket_id": "3"}]},
        {"id": 112, "value": [{"user_id": "agent-7"}]}]},
    {"id": 3, "custom_fields": []},
]


def renamed(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**d, "title": f"{d.get('title')} (renamed)"} for d in definitions]


def _other(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1_000
    if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        return [{k: f"twin-{v}" for k, v in item.items()} for item in value]
    if isinstance(value, list):
        return ["twin"]
    if isinstance(value, str) and value[:4].isdigit():
        return "1999-12-31"
    return None if value in (None, "") else f"twin-{value}"


def twin(world: World, field_ids: frozenset[str]) -> World:
    definitions, records = copy.deepcopy(world)
    for d in definitions:
        if str(d.get("id")) in field_ids:
            d["title"] = f"Twin {d['id']} label"
            for option in d.get("custom_field_options") or ():
                option["name"] = f"Twin option {option['id']}"
    for i, record in enumerate(records):
        kept = []
        for item in record.get("custom_fields") or ():
            if str(item.get("id")) in field_ids:
                if i == 0:
                    continue  # absent in the twin
                item = {**item, "value": _other(item.get("value"))}  # noqa: PLW2901
            kept.append(item)
        record["custom_fields"] = kept
    return definitions, records


def fake_case(source: AttributeSource | None = None, name: str = "fake_tickets") -> ConformanceCase:
    return ConformanceCase(
        name=name, source=source or FakeTicketsSource(), definitions=DEFINITIONS, records=RECORDS,
        attribute_ids=ATTRIBUTE_IDS, renamed=renamed, twin=twin,
        hidden={END_USER: HIDDEN_FROM_END_USERS, STAFF: frozenset()}, connector_id="conn-fake-1",
        connector_name="FAKE_TICKETS",
    )


# ---------------------------------------------------------------- broken adapters, one per check

class CapsSilently(FakeTicketsSource):
    """Keeps a running count and drops every field past the third, with nothing counted."""

    def __init__(self) -> None:
        self.seen = 0

    def field_spec(self, raw: dict[str, Any]) -> FieldSpec | None:
        spec = super().field_spec(raw)
        if spec is None:
            return None
        self.seen += 1
        return spec if self.seen <= 3 else None


class KeysByLabel(FakeTicketsSource):
    """Uses the field's label as its id, so a rename makes a new key."""

    def field_id(self, raw: dict[str, Any]) -> str:
        return str(raw.get("title") or "")


class CallsPerRecord(FakeTicketsSource):
    """Fetches each value with a request of its own."""

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        socket.create_connection(("example.invalid", 443), timeout=0.01)
        return raw


class TypesTextAsNumber(FakeTicketsSource):
    """Declares a text field as a number."""

    def field_spec(self, raw: dict[str, Any]) -> FieldSpec | None:
        spec = super().field_spec(raw)
        if spec is not None and raw.get("type") == "text":
            return FieldSpec(**{**spec.__dict__, "type": AttributeType.NUMBER})
        return spec


class TypesMultiselectAsNumber(FakeTicketsSource):
    """Declares a multi-select as a list of numbers: its text options are no value of that type."""

    def field_spec(self, raw: dict[str, Any]) -> FieldSpec | None:
        spec = super().field_spec(raw)
        if spec is not None and raw.get("type") == "multiselect":
            return FieldSpec(**{**spec.__dict__, "type": AttributeType.NUMBER})
        return spec


class OpensUnknownAudience(FakeTicketsSource):
    """Reads "the source does not say" and "staff only" as visible to everyone."""

    def audiences(self, raw: dict[str, Any]) -> frozenset[str] | None:
        return self.record_audiences


class LeaksHiddenNames(FakeTicketsSource):
    """Classifies every field right, then gives an open field every staff-only option name as an alias."""

    def __init__(self) -> None:
        self.hidden_names: tuple[str, ...] = ()

    def field_spec(self, raw: dict[str, Any]) -> FieldSpec | None:
        spec = super().field_spec(raw)
        if spec is not None and raw.get("visible_in_portal") is False:
            self.hidden_names = (*self.hidden_names, spec.label)
        if spec is not None and str(raw.get("id")) == "106":
            return FieldSpec(**{**spec.__dict__, "aliases": (*spec.aliases, *self.hidden_names)})
        return spec


class DeclaresUnknownRole(FakeTicketsSource):
    """Publishes a declaration the platform's registries refuse."""

    class _Declaration:
        version = 1

        def validate(self) -> str:
            raise ValueError("record type 'TICKET': role 'watched_by' is not a person role")

    def declaration(self) -> Any:  # noqa: ANN401
        return self._Declaration()


class ReadsProposedMappings(FakeTicketsSource):
    """Labels a field with its proposed shared name, which activates the mapping."""

    def field_spec(self, raw: dict[str, Any]) -> FieldSpec | None:
        spec = super().field_spec(raw)
        mapped = {m.field_id: m.shared_name for m in self.proposed_mappings}
        if spec is not None and spec.field_id in mapped:
            return FieldSpec(**{**spec.__dict__, "label": mapped[spec.field_id]})
        return spec


BROKEN: dict[str, type[FakeTicketsSource]] = {
    "complete_definitions": CapsSilently,
    "rename_keeps_key": KeysByLabel,
    "values_from_list_call": CallsPerRecord,
    "values_readable_as_declared": TypesTextAsNumber,
    "fails_closed": OpensUnknownAudience,
    "hidden_twin": LeaksHiddenNames,
    "declaration_valid": DeclaresUnknownRole,
    "mappings_inactive": ReadsProposedMappings,
}
