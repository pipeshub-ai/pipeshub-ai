"""Jira's custom-field catalog entries and issue values, byte for byte against a recorded golden.

The golden was written from the Jira implementation before its plumbing moved into the shared adapter kit, so any
change the kit makes to what Jira registers or stores fails here. Regenerate only for a change meant to alter Jira's
output: ``JIRA_ATTRIBUTES_GOLDEN_WRITE=1 pytest <this file>``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

from app.connectors.sources.atlassian.jira import custom_attributes as ca
from app.modules.record_index.catalog import definitions_to_rows

if TYPE_CHECKING:
    import pytest

GOLDEN = Path(__file__).parent / "goldens" / "custom_attributes.json"
_CT = "com.atlassian.jira.plugin.system.customfieldtypes:"


def _field(fid: str, name: str, type_: str, custom: str = "", items: str = "", **kw: object) -> dict:
    schema = {"type": type_, "custom": custom}
    if items:
        schema["items"] = items
    return {"id": fid, "name": name, "custom": True, "schema": schema, **kw}


# Every shape the site field list can take, in no particular order (Jira's /field order is not stable).
FIELD_LIST = [
    _field("customfield_10300", "Release train", "option", _CT + "select", clauseNames=["cf[10300]", "Release train"]),
    _field("customfield_10016", "Story point estimate", "number", _CT + "float",
           clauseNames=["cf[10016]", "Story point estimate", "story_points"]),
    _field("customfield_10020", "Sprint", "array", "com.pyxis.greenhopper.jira:gh-sprint", items="json"),
    _field("customfield_10019", "Rank", "any", "com.pyxis.greenhopper.jira:gh-lexo-rank"),
    _field("customfield_10014", "Epic Link", "any", "com.pyxis.greenhopper.jira:gh-epic-link"),
    _field("customfield_10017", "Epic colour", "string", "com.pyxis.greenhopper.jira:gh-epic-color"),
    _field("customfield_10040", "Go-live", "date", _CT + "datepicker", clauseNames=["Go-live", "customfield_10040"]),
    _field("customfield_10041", "Signed off at", "datetime", _CT + "datetime"),
    _field("customfield_10050", "Support level", "option", _CT + "radiobuttons"),
    _field("customfield_10051", "Platforms", "array", _CT + "multiselect", items="option"),
    _field("customfield_10052", "Tags", "array", _CT + "labels", items="string"),
    _field("customfield_10053", "Region / country", "option-with-child", _CT + "cascadingselect"),
    _field("customfield_10054", "Notes", "string", _CT + "textarea"),
    _field("customfield_10055", "Approver", "user", _CT + "userpicker"),
    _field("customfield_10056", "Reviewers", "array", _CT + "multiuserpicker", items="user"),
    _field("customfield_10057", "Code", "string", _CT + "textfield"),
    _field("customfield_10058", "Fix in", "array", _CT + "multiversion", items="version"),
    _field("customfield_10059", "  ", "number", _CT + "float"),
    {"id": "customfield_10060", "untranslatedName": "Kostenstelle", "custom": True,
     "schema": {"type": "string", "custom": _CT + "textfield"}},
    {"id": "customfield_10061", "name": "No schema", "custom": True},
    {"id": "customfield_10062", "name": "Bad schema", "custom": True, "schema": "number"},
    {"id": "", "name": "No id", "custom": True, "schema": {"type": "number"}},
    {"id": "customfield_10063", "name": "Has spaces in id?", "custom": True, "schema": {"type": "number"}},
    {"id": "customfield_x", "name": "Odd id", "custom": True, "schema": {"type": "number"}},
    {"id": "customfield_10064", "name": "Customer tier", "custom": True, "schema": {"type": "string"},
     "clauseNames": ["Customer tier", "cf[10064]", "tier"]},
    _field("customfield_10065", "Risk score", "number", "ari:cloud:ecosystem::extension/0e1f/static/risk-score"),
    _field("customfield_10066", "Owning group", "group", _CT + "grouppicker"),
    _field("customfield_10067", "Found in", "version", _CT + "version"),
    _field("customfield_10068", "Customer project", "project", _CT + "project"),
    {"id": "summary", "name": "Summary", "custom": False, "schema": {"type": "string"}},
    {"id": "priority", "name": "Priority", "schema": {"type": "priority"}},
    "not an object",
]

ISSUES = [
    {"customfield_10016": 5, "customfield_10040": "2026-03-01", "customfield_10041": "2026-03-02T10:11:12.000+0100",
     "customfield_10050": {"value": "Gold", "id": "10"}, "customfield_10051": [{"value": "Web"}, {"value": "iOS"}],
     "customfield_10052": ["alpha", "", None, "beta"], "customfield_10053": {"value": "EMEA", "child": {"value": "France"}},
     "customfield_10057": "", "customfield_10055": {"accountId": "abc"}, "customfield_10300": {"value": "Q3"},
     "customfield_10060": "CC-7", "customfield_10064": "Platinum", "summary": "S",
     "customfield_10056": [{"accountId": "r1", "accountType": "atlassian"}, {"accountId": "r2"}],
     "customfield_10058": [{"id": "1", "name": "2.0"}, {"id": "2", "name": "2.1"}], "customfield_10065": 7,
     "customfield_10066": {"name": "platform-team", "groupId": "g1"}, "customfield_10067": {"id": "3", "name": "1.9"},
     "customfield_10068": {"key": "OPS", "name": "Ops"}},
    {"customfield_10016": 0, "customfield_10051": [], "customfield_10052": [None, ""],
     "customfield_10053": {"value": "APAC"}, "customfield_10050": {"name": "Silver"}, "customfield_10057": "X-1",
     "customfield_10055": {"accountId": " "}, "customfield_10056": [{"accountId": "r1"}, {"accountType": "app"}]},
    {"customfield_10016": 2.5, "customfield_10053": {"value": "AMER", "child": None},
     "customfield_10050": {"id": "11"}, "customfield_10051": [{"value": "Android"}, {"name": "Desktop"}, {"id": "9"}]},
    {},
]


def _observed(connector_id: str = "jira-site-1") -> dict:
    definitions, left_out = ca.catalog_definitions(FIELD_LIST, connector_id=connector_id, connector_name="JIRA")
    by_id = {d.field_id: d for d in ca.fetched_definitions(definitions)}
    return {
        "definitions": definitions_to_rows(definitions),
        "left_out": left_out,
        "fetched": [d.field_id for d in ca.fetched_definitions(definitions)],
        "issues": [ca.issue_attributes(issue, by_id) for issue in ISSUES],
    }


def _bounded(monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setattr(ca, "MAX_CATALOG_ATTRIBUTES_PER_CONNECTOR", 4)
    monkeypatch.setattr(ca, "MAX_FETCHED_ATTRIBUTES", 2)
    return _observed()


def _text(monkeypatch: pytest.MonkeyPatch) -> str:
    unbounded = _observed()
    return json.dumps({"unbounded": unbounded, "bounded": _bounded(monkeypatch)}, indent=1, sort_keys=True,
                      ensure_ascii=False) + "\n"


def test_jira_custom_attributes_match_the_recorded_golden(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _text(monkeypatch)
    if os.environ.get("JIRA_ATTRIBUTES_GOLDEN_WRITE") == "1":
        GOLDEN.write_text(text, encoding="utf-8")
    assert text == GOLDEN.read_text(encoding="utf-8")
