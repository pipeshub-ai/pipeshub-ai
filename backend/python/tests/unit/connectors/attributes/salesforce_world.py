"""A small Salesforce org for the attribute adapter tests: describe answers of three objects and the rows their
record queries return, with the messy cases a real org has.

- one label on two API names (``Region__c`` and ``Sales_Region__c``, both "Region", on Opportunity);
- one API name on two objects (``Region__c`` on Opportunity and Case);
- a deactivated picklist value still offered by describe (``APAC_Legacy``), and a deleted one a row still holds
  (``LATAM``, in no describe);
- empty values: null, an empty string, an empty multi-select;
- a formula field (``Margin__c``, ``calculated``);
- a managed-package field (``acme__Tier__c``);
- types that are not attributes: long text, rich text, a lookup, an encrypted text, a location, a time;
- a standard field (``custom`` false) and a field describe marks ``deprecatedAndHidden``.

Every row is the form ``custom_fields.row_values`` gives: custom fields by qualified name, multi-selects split.
"""

from __future__ import annotations

import copy
from typing import Any

from app.connectors.sources.salesforce.custom_fields import RECORD_READER, SOBJECT_KEY


def _field(sobject: str, name: str, label: str, type_: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {SOBJECT_KEY: sobject, "name": name, "label": label, "type": type_, "custom": name.endswith("__c"),
            "calculated": False, "updateable": True, "nillable": True, "picklistValues": [], **extra}


def _values(*pairs: tuple[str, bool]) -> list[dict[str, Any]]:
    return [{"value": v, "label": v.replace("_", " "), "active": active, "defaultValue": False} for v, active in pairs]


DESCRIBE_FIELDS: list[dict[str, Any]] = [
    _field("Opportunity", "Name", "Opportunity Name", "string", custom=False),
    _field("Opportunity", "Amount", "Amount", "currency", custom=False),
    _field("Opportunity", "Region__c", "Region", "picklist",
           picklistValues=_values(("EMEA", True), ("AMER", True), ("APAC_Legacy", False))),
    _field("Opportunity", "Sales_Region__c", "Region", "string"),
    _field("Opportunity", "Deal_Score__c", "Deal Score", "double"),
    _field("Opportunity", "Renewal__c", "Renewal", "boolean", nillable=False),
    _field("Opportunity", "Go_Live__c", "Go-Live Date", "date"),
    _field("Opportunity", "Modules__c", "Modules", "multipicklist",
           picklistValues=_values(("Billing", True), ("Search", True), ("Reports", True))),
    _field("Opportunity", "Margin__c", "Margin", "percent", calculated=True, updateable=False,
           calculatedFormula="(Amount - Cost__c) / Amount"),
    _field("Opportunity", "acme__Tier__c", "Tier", "string"),
    _field("Opportunity", "Deal_Notes__c", "Deal Notes", "textarea", length=32768, extraTypeInfo="plaintextarea"),
    _field("Opportunity", "Partner__c", "Partner", "reference", referenceTo=["Account"], relationshipName="Partner__r"),
    _field("Opportunity", "Discount_Code__c", "Discount Code", "encryptedstring"),
    _field("Case", "Region__c", "Region", "picklist", picklistValues=_values(("EMEA", True), ("AMER", True))),
    _field("Case", "Escalation_Level__c", "Escalation Level", "picklist",
           picklistValues=_values(("L1", True), ("L2", True), ("L3", True))),
    _field("Case", "SLA_Due__c", "SLA Due", "datetime"),
    _field("Case", "Root_Cause__c", "Root Cause", "textarea", length=131072, extraTypeInfo="richtextarea",
           htmlFormatted=True),
    _field("Case", "Site__c", "Site", "location"),
    _field("Task", "Call_Outcome__c", "Call Outcome", "string"),
    _field("Task", "Minutes__c", "Minutes", "int"),
    _field("Task", "Callback_At__c", "Callback Time", "time"),
    _field("Task", "Old_Flag__c", "Old Flag", "boolean", deprecatedAndHidden=True),
]

ATTRIBUTE_IDS = frozenset({
    "Opportunity.Region__c", "Opportunity.Sales_Region__c", "Opportunity.Deal_Score__c", "Opportunity.Renewal__c",
    "Opportunity.Go_Live__c", "Opportunity.Modules__c", "Opportunity.Margin__c", "Opportunity.acme__Tier__c",
    "Case.Region__c", "Case.Escalation_Level__c", "Case.SLA_Due__c", "Task.Call_Outcome__c", "Task.Minutes__c",
})

ROWS: list[dict[str, Any]] = [
    {"Opportunity.Region__c": "EMEA", "Opportunity.Sales_Region__c": "North", "Opportunity.Deal_Score__c": 82.5,
     "Opportunity.Renewal__c": True, "Opportunity.Go_Live__c": "2026-03-01", "Opportunity.Modules__c": ["Billing",
     "Search"], "Opportunity.Margin__c": 31.0, "Opportunity.acme__Tier__c": "Gold"},
    # A value deleted from the picklist stays on the row; empties of every shape.
    {"Opportunity.Region__c": "LATAM", "Opportunity.Sales_Region__c": "", "Opportunity.Deal_Score__c": None,
     "Opportunity.Renewal__c": False, "Opportunity.Go_Live__c": None, "Opportunity.Modules__c": [],
     "Opportunity.Margin__c": None, "Opportunity.acme__Tier__c": None},
    {"Case.Region__c": "AMER", "Case.Escalation_Level__c": "L2", "Case.SLA_Due__c": "2026-02-10T17:30:00.000+0000"},
    {"Case.Region__c": None, "Case.Escalation_Level__c": "L3", "Case.SLA_Due__c": None},
    {"Task.Call_Outcome__c": "Left voicemail", "Task.Minutes__c": 12},
    {},
]

#: Field-level security can hide every custom field from any reader of its record.
HIDDEN = {RECORD_READER: ATTRIBUTE_IDS}


def renamed(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**d, "label": f"{d['label']} (renamed)"} for d in definitions]


def _other(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1_000
    if isinstance(value, list):
        return [f"twin-{v}" for v in value] or ["twin"]
    if isinstance(value, str) and value[:4].isdigit():
        return "1999-12-31"
    return f"twin-{value}" if value else "twin"


def twin(world: tuple[list[dict[str, Any]], list[dict[str, Any]]],
         field_ids: frozenset[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    definitions, rows = copy.deepcopy(world)
    for d in definitions:
        if f"{d[SOBJECT_KEY]}.{d['name']}" in field_ids:
            d["label"] = f"Twin {d['name']} label"
            d["picklistValues"] = [{**o, "value": f"twin-{o['value']}", "label": f"Twin {o['label']}"}
                                   for o in d.get("picklistValues") or ()]
    for i, row in enumerate(rows):
        for fid in field_ids & set(row):
            if i == 0:
                del row[fid]
            else:
                row[fid] = _other(row[fid])
    return definitions, rows
