"""A messy Zendesk account for the attribute adapter: ``GET /ticket_fields`` items and incremental-export tickets.

It holds what a real account holds: system fields beside custom ones, one title on two field ids (one shown in the
portal, one not), a field whose portal flag is missing, a deactivated field, a ticket holding an option the field no
longer lists, empty values of every shape, and the types that are not attributes (long text, a card fragment, a
lookup to a custom object).
"""

from __future__ import annotations

import copy
from typing import Any

from app.connectors.sources.zendesk.custom_fields import END_USER, STAFF

TICKET_FIELDS: list[dict[str, Any]] = [
    {"id": 1, "type": "subject", "title": "Subject", "removable": False, "visible_in_portal": True, "active": True},
    {"id": 2, "type": "priority", "title": "Priority", "removable": False, "visible_in_portal": True, "active": True},
    {"id": 3, "type": "assignee", "title": "Assignee", "removable": False, "visible_in_portal": True, "active": True},
    {"id": 360001, "type": "tagger", "title": "Region", "raw_title": "{{dc.region}}", "title_in_portal": "Your region",
     "visible_in_portal": True, "active": True,
     "custom_field_options": [{"id": 11, "name": "EMEA", "value": "emea"}, {"id": 12, "name": "APAC", "value": "apac"}]},
    # The same title on a second field, shown to staff alone.
    {"id": 360002, "type": "tagger", "title": "Region", "visible_in_portal": False, "active": True,
     "custom_field_options": [{"id": 21, "name": "EU legal", "value": "eu_legal"},
                              {"id": 22, "name": "US legal", "value": "us_legal"}]},
    {"id": 360003, "type": "multiselect", "title": "Products", "visible_in_portal": True, "active": True,
     "custom_field_options": [{"id": 31, "name": "Web", "value": "web"}, {"id": 32, "name": "Mobile", "value": "mobile"},
                              {"id": 33, "name": "Web", "value": "web_legacy"}]},
    {"id": 360004, "type": "integer", "title": "Seats", "visible_in_portal": True, "active": True},
    {"id": 360005, "type": "decimal", "title": "ARR", "visible_in_portal": False, "active": True},
    # No portal flag: not shown to be visible to end users.
    {"id": 360006, "type": "checkbox", "title": "VIP", "active": True},
    {"id": 360007, "type": "date", "title": "Renewal date", "visible_in_portal": True, "active": True},
    {"id": 360008, "type": "text", "title": "Order number", "title_in_portal": "Your order number",
     "visible_in_portal": True, "active": True},
    {"id": 360009, "type": "textarea", "title": "Agent notes", "visible_in_portal": False, "active": True},
    {"id": 360010, "type": "partialcreditcard", "title": "Card", "visible_in_portal": True, "active": True},
    # A lookup to a custom object: its value is a record id, so it is no attribute. Lookups to users, organizations
    # and tickets are (test_zendesk_lookup_and_staff_fields.py).
    {"id": 360011, "type": "lookup", "title": "Account record", "relationship_target_type": "zen:custom_object:account",
     "visible_in_portal": False, "active": True},
    {"id": 360012, "type": "tagger", "title": "Old tier", "visible_in_portal": True, "active": False,
     "custom_field_options": [{"id": 41, "name": "Gold", "value": "gold"}]},
    # Never filled on any ticket.
    {"id": 360013, "type": "regexp", "title": "Case code", "visible_in_portal": True, "active": True},
]

ATTRIBUTE_IDS = frozenset({"360001", "360002", "360003", "360004", "360005", "360006", "360007", "360008", "360012",
                           "360013"})
#: 360012 is deactivated: Zendesk shows it on no form, so its portal flag no longer opens it to end users.
RESTRICTED_IDS = frozenset({"360002", "360005", "360006", "360012"})
#: audience -> field ids Zendesk does not show it.
HIDDEN = {STAFF: frozenset(), END_USER: RESTRICTED_IDS}


def _custom(**values: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    return [{"id": int(fid), "value": value} for fid, value in values.items()]


TICKETS: list[dict[str, Any]] = [
    {"id": 501, "subject": "Login fails", "tags": ["emea"], "custom_fields": _custom(**{
        "360001": "emea", "360002": "eu_legal", "360003": ["web", "mobile"], "360004": 12, "360005": "1500.50",
        "360006": True, "360007": "2027-01-31", "360008": "A-1", "360009": "called twice", "360010": "XXXX1234",
        "360011": "9001", "360012": "gold", "360013": None})},
    # "na" is an option Region no longer lists; the rest are empty in every shape Zendesk uses.
    {"id": 502, "subject": "Invoice", "custom_fields": _custom(**{
        "360001": "na", "360002": "us_legal", "360003": [], "360004": "7", "360005": 10, "360006": False,
        "360007": None, "360008": "", "360013": ""})},
    {"id": 503, "subject": "No fields", "custom_fields": []},
    {"id": 504, "subject": "Older payload"},
]


def renamed(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for raw in definitions:
        d = dict(raw)
        for name in ("title", "title_in_portal"):
            if str(d.get(name) or "").strip():
                d[name] = f"{d[name]} (renamed)"
        out.append(d)
    return out


def _other(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, bool):
        return not value
    if isinstance(value, list):
        return [f"twin-{v}" for v in value] or ["twin"]
    if isinstance(value, (int, float)):
        return value + 1_000
    if isinstance(value, str) and value[:4].isdigit():
        return "1999-12-31"
    return f"twin-{value}" if value else value


def twin(world: tuple[list[dict[str, Any]], list[dict[str, Any]]],
         field_ids: frozenset[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The world with those fields' titles, options and values changed, and their values on the first ticket gone."""
    definitions, records = copy.deepcopy(world)
    for d in definitions:
        if str(d.get("id")) in field_ids:
            d["title"] = f"Twin {d['id']} title"
            d["custom_field_options"] = [{**o, "name": f"Twin {o['name']}", "value": f"twin-{o['value']}"}
                                         for o in d.get("custom_field_options") or ()]
    for i, record in enumerate(records):
        kept = []
        for item in record.get("custom_fields") or ():
            if str(item["id"]) not in field_ids:
                kept.append(item)
            elif i != 0:
                kept.append({**item, "value": _other(item["value"])})
        if "custom_fields" in record:
            record["custom_fields"] = kept
    return definitions, records
