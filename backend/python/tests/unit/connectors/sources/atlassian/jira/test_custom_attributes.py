"""Jira custom fields as catalog attributes and issue values (``jira/custom_attributes.py``)."""

from __future__ import annotations

from app.config.constants.arangodb import Connectors
from app.connectors.sources.atlassian.jira import custom_attributes as ca
from app.models import entities
from app.models.entities import TicketRecord, parse_source_attributes
from app.modules.attributes.claims import Unreadable, unreadable
from app.modules.attributes.definition import Cardinality
from app.modules.record_index.catalog import AttributeType
from app.services.graph_db import attr_rev

_CT = "com.atlassian.jira.plugin.system.customfieldtypes:"


def _field(fid: str, name: str, type_: str, custom: str = "", items: str = "", **kw: object) -> dict:
    schema = {"type": type_, "custom": custom}
    if items:
        schema["items"] = items
    return {"id": fid, "name": name, "custom": True, "schema": schema, **kw}


FIELDS = [
    _field("customfield_1", "Story point estimate", "number", _CT + "float",
           clauseNames=["cf[1]", "Story point estimate", "story_points"]),
    _field("customfield_2", "Go-live", "date", _CT + "datepicker"),
    _field("customfield_3", "Support level", "option", _CT + "select"),
    _field("customfield_4", "Platforms", "array", _CT + "multiselect", items="option"),
    _field("customfield_5", "Region / country", "option-with-child", _CT + "cascadingselect"),
    _field("customfield_6", "Notes", "string", _CT + "textarea"),
    _field("customfield_7", "Approver", "user", _CT + "userpicker"),
    _field("customfield_8", "Sprint", "array", "com.pyxis.greenhopper.jira:gh-sprint", items="json"),
    _field("customfield_9", "Code", "string", _CT + "textfield"),
    {"id": "summary", "name": "Summary", "custom": False, "schema": {"type": "string"}},
]


def _defs() -> dict:
    defs, left_out = ca.catalog_definitions(FIELDS, connector_id="jira-1", connector_name="JIRA")
    assert left_out == 0
    return {d.field_id: d for d in defs}


def test_filterable_custom_fields_become_attributes_and_the_rest_do_not() -> None:
    defs = _defs()
    assert set(defs) == {"customfield_1", "customfield_2", "customfield_3", "customfield_4", "customfield_5", "customfield_9"}
    assert defs["customfield_1"].type is AttributeType.NUMBER and defs["customfield_2"].type is AttributeType.DATE
    assert defs["customfield_4"].type is AttributeType.KEYWORD
    assert defs["customfield_1"].key == "jira-1/customfield_1" and defs["customfield_1"].label == "Story point estimate"
    assert "story_points" in defs["customfield_1"].aliases and "cf[1]" not in defs["customfield_1"].aliases


def test_a_multi_select_holds_many_values_and_a_select_one() -> None:
    defs = _defs()
    assert defs["customfield_4"].cardinality is Cardinality.MANY
    assert defs["customfield_3"].cardinality is Cardinality.ONE
    assert defs["customfield_1"].cardinality is Cardinality.ONE


def test_the_catalog_takes_every_filterable_field_and_only_its_bound_counts_one_out(monkeypatch) -> None:
    # The catalog is looked up by name, never listed: a site's 1,200th field must still be found.
    many = [_field(f"customfield_{n}", f"Field {n}", "number", _CT + "float") for n in range(10_001, 13_001)]
    defs, left_out = ca.catalog_definitions(many, connector_id="jira-1", connector_name="JIRA")
    assert len(defs) == 3000 and left_out == 0
    monkeypatch.setattr(ca, "MAX_CATALOG_ATTRIBUTES_PER_CONNECTOR", 2)
    defs, left_out = ca.catalog_definitions(FIELDS, connector_id="jira-1", connector_name="JIRA")
    assert [d.field_id for d in defs] == ["customfield_1", "customfield_2"] and left_out == 4


def test_the_fields_asked_for_are_the_first_by_id_so_a_new_field_never_pushes_one_out(monkeypatch) -> None:
    monkeypatch.setattr(ca, "MAX_FETCHED_ATTRIBUTES", 3)
    site = [_field(f"customfield_{n}", f"F{n}", "number", _CT + "float") for n in (10_300, 10_016, 10_200, 10_050)]
    before, _ = ca.catalog_definitions(site, connector_id="jira-1", connector_name="JIRA")
    after, _ = ca.catalog_definitions([_field("customfield_10400", "New", "number", _CT + "float"), *site],
                                      connector_id="jira-1", connector_name="JIRA")
    asked = [d.field_id for d in ca.fetched_definitions(before)]
    assert asked == ["customfield_10016", "customfield_10050", "customfield_10200"]
    assert [d.field_id for d in ca.fetched_definitions(after)] == asked


def test_issue_values_are_read_per_field_type_and_empty_ones_left_out() -> None:
    issue = {
        "customfield_1": 5, "customfield_2": "2026-03-01", "customfield_3": {"value": "Gold", "id": "10"},
        "customfield_4": [{"value": "Web"}, {"value": "iOS"}],
        "customfield_5": {"value": "EMEA", "child": {"value": "France"}},
        "customfield_9": "", "customfield_7": {"accountId": "abc"},
    }
    values = ca.issue_attributes(issue, _defs())
    assert values == {"jira-1/customfield_1": 5, "jira-1/customfield_2": "2026-03-01", "jira-1/customfield_3": "Gold",
                      "jira-1/customfield_4": ["Web", "iOS"], "jira-1/customfield_5": "EMEA / France"}


def test_a_select_given_by_id_alone_is_unreadable_never_empty() -> None:
    """Jira holds an option there; with neither its value nor its name we cannot say which, so the record must not count
    as holding none."""
    assert ca.SOURCE.plain_value({"id": "11"}) is Unreadable.READ_FAILED
    assert ca.SOURCE.plain_value({"id": "11", "name": None}) is Unreadable.READ_FAILED
    assert ca.SOURCE.plain_value({}) is None
    assert ca.SOURCE.plain_value({"name": "Gold", "id": "11"}) == "Gold"
    values = ca.issue_attributes({"customfield_3": {"id": "11"}, "customfield_1": 5}, _defs())
    assert values == {"jira-1/customfield_1": 5, "jira-1/customfield_3": unreadable(Unreadable.READ_FAILED)}


def test_a_ticket_stores_its_source_attributes_on_the_record_as_text_every_graph_holds(monkeypatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)  # the upsert writes the map itself
    values = {"jira-1/customfield_1": 5, "jira-1/customfield_4": ["Web"]}
    record = TicketRecord(id="t1", org_id="org", record_name="T", record_type="TICKET", external_record_id="1",
                          version=1, origin="CONNECTOR", connector_name="JIRA", connector_id="jira-1",
                          source_attributes=values)
    stored = record.to_arango_base_record()["sourceAttributes"]
    assert isinstance(stored, str) and parse_source_attributes(stored) == values
    assert parse_source_attributes("not json") is None and parse_source_attributes("[1]") is None
