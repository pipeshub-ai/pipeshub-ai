"""Jira custom fields as catalog attributes and issue values (``jira/custom_attributes.py``)."""

from __future__ import annotations

from app.config.constants.arangodb import Connectors
from app.connectors.sources.atlassian.jira import custom_attributes as ca
from app.models import entities
from app.models.entities import TicketRecord, parse_source_attributes
from app.modules.attributes.claims import Unreadable, unreadable
from app.modules.attributes.definition import Cardinality, Visibility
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
    assert set(defs) == {"customfield_1", "customfield_2", "customfield_3", "customfield_4", "customfield_5",
                         "customfield_7", "customfield_9"}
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
    assert [d.field_id for d in defs] == ["customfield_1", "customfield_2"] and left_out == 5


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
                      "jira-1/customfield_4": ["Web", "iOS"], "jira-1/customfield_5": "EMEA / France",
                      "jira-1/customfield_7": "u:abc"}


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


PICKERS = [
    _field("customfield_20", "Approver", "user", _CT + "userpicker"),
    _field("customfield_21", "Reviewers", "array", _CT + "multiuserpicker", items="user"),
    _field("customfield_22", "Found in", "version", _CT + "version"),
    _field("customfield_23", "Fix in", "array", _CT + "multiversion", items="version"),
    _field("customfield_24", "Owning group", "group", _CT + "grouppicker"),
    _field("customfield_25", "Groups", "array", _CT + "multigrouppicker", items="group"),
    _field("customfield_26", "Customer project", "project", _CT + "project"),
    _field("customfield_27", "Docs", "string", _CT + "url"),
    _field("customfield_28", "Risk score", "number", "ari:cloud:ecosystem::extension/0e1f/static/risk-score"),
    _field("customfield_29", "Rank", "any", "com.pyxis.greenhopper.jira:gh-lexo-rank"),
    _field("customfield_30", "Story points", "number", "com.pyxis.greenhopper.jira:jsw-story-points"),
    _field("customfield_31", "Request type", "sd-customerrequesttype", "com.atlassian.servicedesk:vp-origin"),
    _field("customfield_32", "Team", "any", "com.atlassian.teams:rm-teams-custom-field-team"),
    _field("customfield_33", "Squad", "team", _CT + "atlassian-team"),
]


def _picker_defs() -> dict:
    defs, _ = ca.catalog_definitions(PICKERS, connector_id="jira-1", connector_name="JIRA")
    return {d.field_id: d for d in defs}


def test_user_pickers_are_person_attributes_one_or_many() -> None:
    defs = _picker_defs()
    assert defs["customfield_20"].type is AttributeType.PERSON and defs["customfield_20"].cardinality is Cardinality.ONE
    assert defs["customfield_21"].type is AttributeType.PERSON and defs["customfield_21"].cardinality is Cardinality.MANY


def test_version_and_group_pickers_are_keywords_and_a_project_picker_is_left_out() -> None:
    defs = _picker_defs()
    for fid, many in (("customfield_22", False), ("customfield_23", True), ("customfield_24", False),
                      ("customfield_25", True)):
        assert defs[fid].type is AttributeType.KEYWORD, fid
        assert defs[fid].cardinality is (Cardinality.MANY if many else Cardinality.ONE), fid
    # A project the reader cannot open would be named by its value.
    assert "customfield_26" not in defs
    assert defs["customfield_27"].type is AttributeType.KEYWORD
    assert "customfield_29" not in defs and "customfield_31" not in defs


def test_a_user_picker_value_is_the_account_in_its_stored_person_form() -> None:
    values = ca.issue_attributes({
        "customfield_20": {"accountId": "5b10a2844c20165700ede21g", "accountType": "atlassian", "displayName": "X"},
        "customfield_21": [{"accountId": "r1"}, {"accountId": "r2", "active": False}],
        "customfield_22": {"id": "10", "name": "1.9", "released": True},
        "customfield_23": [{"id": "11", "name": "2.0"}, {"id": "12", "name": "2.1"}],
        "customfield_24": {"name": "platform-team", "groupId": "g1"},
        "customfield_27": "https://docs.example.com/a",
    }, _picker_defs())
    assert values == {
        "jira-1/customfield_20": "u:5b10a2844c20165700ede21g", "jira-1/customfield_21": ["u:r1", "u:r2"],
        "jira-1/customfield_22": "1.9", "jira-1/customfield_23": ["2.0", "2.1"],
        "jira-1/customfield_24": "platform-team", "jira-1/customfield_27": "https://docs.example.com/a",
    }


def test_a_user_without_a_usable_account_id_is_unreadable_never_empty() -> None:
    """Jira names a person there; a value with no account id cannot say which, so the issue must not count as naming
    nobody, and a list with one such person is not the whole list."""
    for user in ({"accountType": "app"}, {"accountId": ""}, {"accountId": " a1"}, {"accountId": None}):
        assert ca.SOURCE.plain_value(user) is Unreadable.READ_FAILED, user
    values = ca.issue_attributes({"customfield_20": {"accountId": ""},
                                  "customfield_21": [{"accountId": "r1"}, {"accountType": "app"}]}, _picker_defs())
    assert values == {"jira-1/customfield_20": unreadable(Unreadable.READ_FAILED),
                      "jira-1/customfield_21": unreadable(Unreadable.READ_FAILED)}


def test_a_field_of_a_type_jira_defines_is_open_to_issue_readers_and_an_app_s_is_restricted() -> None:
    """Jira shows its own fields to every reader of the issue; an app's field type may be hidden by the app from some
    of them, and the field list does not say so."""
    defs = _picker_defs()
    assert defs["customfield_28"].visibility is Visibility.RESTRICTED and defs["customfield_28"].fails_closed
    for fid in ("customfield_20", "customfield_21", "customfield_22", "customfield_27", "customfield_30"):
        assert defs[fid].visibility is Visibility.RECORD, fid
    untyped, _ = ca.catalog_definitions([{"id": "customfield_40", "name": "Tier", "custom": True,
                                          "schema": {"type": "string"}}], connector_id="jira-1", connector_name="JIRA")
    assert [d.visibility for d in untyped] == [Visibility.RESTRICTED]


def test_the_team_field_is_a_keyword_by_team_name_and_a_team_not_visible_is_unreadable() -> None:
    defs = _picker_defs()
    assert defs["customfield_32"].type is AttributeType.KEYWORD and defs["customfield_32"].visibility is Visibility.RECORD
    team = {"id": "36885b3c-1bf0-4f85-a357-c5b858c31de4", "name": "Platform", "title": "Platform", "isVisible": True,
            "isShared": True}
    assert ca.issue_attributes({"customfield_32": team}, defs) == {"jira-1/customfield_32": "Platform"}
    assert ca.issue_attributes({"customfield_32": {**team, "isVisible": False}}, defs) == {
        "jira-1/customfield_32": unreadable(Unreadable.READ_FAILED)}


def test_a_built_in_type_the_spec_does_not_list_is_left_out_never_typed_from_its_schema() -> None:
    """``atlassian-team`` is not among the built-in types ``POST /rest/api/3/field`` lists, so its type is unknown."""
    assert "customfield_33" not in _picker_defs()


def test_pickers_are_typed_by_their_built_in_type_key_not_by_schema_type() -> None:
    """The spec's own example of a multi-user picker gives ``"type": "array"`` without ``items``; an app's field whose
    ``schema.type`` says ``user`` is not a person."""
    site = [_field("customfield_50", "Watchers+", "array", _CT + "multiuserpicker"),
            _field("customfield_51", "App user", "user", "ari:cloud:ecosystem::extension/0e1f/static/u")]
    defs = {d.field_id: d for d in ca.catalog_definitions(site, connector_id="jira-1", connector_name="JIRA")[0]}
    assert defs["customfield_50"].type is AttributeType.PERSON and defs["customfield_50"].cardinality is Cardinality.MANY
    assert "customfield_51" not in defs


def test_a_connect_app_s_field_under_an_atlassian_namespace_is_restricted() -> None:
    """A Connect app's field type is keyed under a ``com.atlassian.`` plugin namespace; only Jira's built-in types,
    Jira Software's and the Team field are open to every issue reader."""
    site = [_field("customfield_60", "Risk", "number", "com.atlassian.plugins.atlassian-connect-plugin:acme__risk"),
            _field("customfield_61", "Tier", "string", "com.atlassian.plugins.atlassian-connect-plugin:acme__tier"),
            _field("customfield_62", "Code", "string", _CT + "textfield"),
            _field("customfield_63", "Story points", "number", "com.pyxis.greenhopper.jira:jsw-story-points"),
            _field("customfield_64", "Team", "any", "com.atlassian.teams:rm-teams-custom-field-team")]
    defs = {d.field_id: d for d in ca.catalog_definitions(site, connector_id="jira-1", connector_name="JIRA")[0]}
    assert defs["customfield_60"].visibility is Visibility.RESTRICTED
    assert defs["customfield_61"].visibility is Visibility.RESTRICTED
    for fid in ("customfield_62", "customfield_63", "customfield_64"):
        assert defs[fid].visibility is Visibility.RECORD, fid


def test_an_app_field_typed_option_with_child_is_left_out() -> None:
    """``option-with-child`` has no official Cloud source: a built-in cascading select is typed by its key, and a
    field of any other type with that schema type is left out rather than guessed a keyword."""
    site = [_field("customfield_70", "Region", "option-with-child", "ari:cloud:ecosystem::extension/0e1f/static/region"),
            _field("customfield_71", "Area", "option-with-child", _CT + "cascadingselect")]
    defs = {d.field_id for d in ca.catalog_definitions(site, connector_id="jira-1", connector_name="JIRA")[0]}
    assert "customfield_70" not in defs
    assert "customfield_71" in defs
