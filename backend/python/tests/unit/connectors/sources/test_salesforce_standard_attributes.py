"""The standard Salesforce fields people filter on that no normalised field holds, and custom lookups, as attributes.

A deal's stage, forecast category, lead source, type, probability and record type, and a case's origin, reason,
escalation and record type, are open to whoever can read the record when field-level security hides them from nobody
who can read the object; otherwise they are no attribute and never asked for. A custom lookup to a user is a PERSON
attribute, one to a deal, case or task a REFERENCE, both restricted like every custom field.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.attributes.kit import source_field_id
from app.connectors.sources.salesforce import custom_fields
from app.connectors.sources.salesforce.api_errors import SalesforceRequestFailed
from app.connectors.sources.salesforce.connector import (
    SalesforceCase,
    SalesforceOpportunity,
)
from app.connectors.sources.salesforce.custom_fields import (
    RECORD_TYPES_KEY,
    SHOWN_KEY,
    SOBJECT_KEY,
    SOURCE,
    describe_items,
    row_values,
)
from app.connectors.sources.salesforce.steps import CASE_SOQL, OPPORTUNITY_SOQL
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import AttributeType, Cardinality, Visibility
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.support.in_memory_config import InMemoryConfigService

CONN = "conn-sf-1"
ORG = "org-sf-1"
RENEWAL_TYPE = "0125g000000AbCdAAK"
MASTER_TYPE = "012000000000000AAA"
RECORD_TYPES = [
    {"recordTypeId": RENEWAL_TYPE, "name": "Renewal", "developerName": "Renewal", "active": True, "master": False},
    {"recordTypeId": MASTER_TYPE, "name": "Master", "developerName": "Master", "active": True, "master": True},
]


def _picklist(*values: str) -> list[dict[str, Any]]:
    return [{"value": v, "label": v, "active": True} for v in values]


OPPORTUNITY_FIELDS: list[dict[str, Any]] = [
    {"name": "Id", "label": "Opportunity ID", "type": "id", "custom": False},
    {"name": "Amount", "label": "Amount", "type": "currency", "custom": False},
    {"name": "StageName", "label": "Stage", "type": "picklist", "custom": False,
     "picklistValues": _picklist("Prospecting", "Negotiation", "Closed Won")},
    {"name": "ForecastCategoryName", "label": "Forecast Category", "type": "picklist", "custom": False,
     "picklistValues": _picklist("Pipeline", "BestCase", "Commit", "Closed", "Omitted")},
    {"name": "LeadSource", "label": "Lead Source", "type": "picklist", "custom": False,
     "picklistValues": _picklist("Web", "Partner Referral")},
    {"name": "Type", "label": "Opportunity Type", "type": "picklist", "custom": False,
     "picklistValues": _picklist("New Business", "Existing Business")},
    {"name": "Probability", "label": "Probability (%)", "type": "percent", "custom": False},
    {"name": "RecordTypeId", "label": "Record Type ID", "type": "reference", "custom": False,
     "referenceTo": ["RecordType"], "relationshipName": "RecordType"},
    {"name": "Champion__c", "label": "Champion", "type": "reference", "custom": True,
     "referenceTo": ["User"], "relationshipName": "Champion__r"},
    {"name": "Parent_Case__c", "label": "Parent Case", "type": "reference", "custom": True,
     "referenceTo": ["Case"], "relationshipName": "Parent_Case__r"},
    {"name": "Partner__c", "label": "Partner", "type": "reference", "custom": True,
     "referenceTo": ["Account"], "relationshipName": "Partner__r"},
    {"name": "Related__c", "label": "Related", "type": "reference", "custom": True,
     "referenceTo": ["Case", "Opportunity"], "relationshipName": "Related__r"},
]
CASE_FIELDS: list[dict[str, Any]] = [
    {"name": "Origin", "label": "Case Origin", "type": "picklist", "custom": False,
     "picklistValues": _picklist("Email", "Phone", "Web")},
    {"name": "Reason", "label": "Case Reason", "type": "picklist", "custom": False,
     "picklistValues": _picklist("Installation", "Breakdown")},
    {"name": "IsEscalated", "label": "Escalated", "type": "boolean", "custom": False},
    {"name": "Status", "label": "Status", "type": "picklist", "custom": False, "picklistValues": _picklist("New")},
    {"name": "RecordTypeId", "label": "Case Record Type", "type": "reference", "custom": False, "referenceTo": ["RecordType"]},
]


def _items(sobject: str, *, shown: bool | None = True, record_types: Any = RECORD_TYPES) -> list[dict[str, Any]]:  # noqa: ANN401
    fields = {"Opportunity": OPPORTUNITY_FIELDS, "Case": CASE_FIELDS}[sobject]
    items = describe_items(sobject, {"fields": fields, "recordTypeInfos": record_types})
    if shown is not None:
        names = custom_fields.STANDARD_FIELDS[sobject]
        items = [{**i, SHOWN_KEY: shown} if i["name"] in names else i for i in items]
    return items


def _definitions(items: list[dict[str, Any]]) -> dict[str, Any]:
    found = custom_fields.attribute_kit_for(CONN, "SALESFORCE").definitions(items)
    return {source_field_id(d): d for d in found.definitions}


# ------------------------------------------------------------------------------------------------- the map

class TestStandardFields:
    def test_each_listed_standard_field_is_an_open_attribute_of_its_kind(self) -> None:
        found = _definitions(_items("Opportunity") + _items("Case"))

        kinds = {fid: (d.type, d.cardinality, d.visibility) for fid, d in found.items() if not fid.endswith("__c")}
        open_enum = (AttributeType.ENUM, Cardinality.ONE, Visibility.RECORD)
        assert kinds == {
            "Opportunity.StageName": open_enum, "Opportunity.ForecastCategoryName": open_enum,
            "Opportunity.LeadSource": open_enum, "Opportunity.Type": open_enum,
            "Opportunity.Probability": (AttributeType.NUMBER, Cardinality.ONE, Visibility.RECORD),
            "Opportunity.RecordTypeId": open_enum,
            "Case.Origin": open_enum, "Case.Reason": open_enum,
            "Case.IsEscalated": (AttributeType.BOOL, Cardinality.ONE, Visibility.RECORD),
        }

    def test_a_picklist_offers_its_values_and_is_named_by_its_label_and_api_name(self) -> None:
        stage = _definitions(_items("Opportunity"))["Opportunity.StageName"]

        assert stage.label == "Stage" and stage.aliases == ("StageName",)
        assert [v for v, _ in stage.enum_values] == ["Prospecting", "Negotiation", "Closed Won"]

    def test_a_record_type_is_chosen_by_id_and_shown_by_name(self) -> None:
        record_type = _definitions(_items("Opportunity"))["Opportunity.RecordTypeId"]

        assert record_type.enum_values == ((RENEWAL_TYPE, "Renewal"), (MASTER_TYPE, "Master"))

    @pytest.mark.parametrize("record_types", [None, 7, [7, {"name": "No id"}]])
    def test_record_types_that_cannot_be_read_offer_no_option(self, record_types: Any) -> None:  # noqa: ANN401
        record_type = _definitions(_items("Opportunity", record_types=record_types))["Opportunity.RecordTypeId"]

        assert record_type.enum_values == ()

    @pytest.mark.parametrize("shown", [False, None])
    def test_a_standard_field_hidden_from_a_reader_or_not_said_to_be_shown_is_no_attribute(
            self, shown: bool | None) -> None:
        found = _definitions(_items("Opportunity", shown=shown) + _items("Case", shown=shown))

        assert not [fid for fid in found if not fid.endswith("__c")]

    def test_a_standard_field_not_listed_is_no_attribute(self) -> None:
        found = _definitions(_items("Opportunity") + _items("Case"))

        assert "Opportunity.Amount" not in found and "Case.Status" not in found and "Opportunity.Id" not in found

    def test_the_standard_fields_sort_ahead_of_the_custom_ones(self) -> None:
        assert SOURCE.field_order("Opportunity.StageName") < SOURCE.field_order("Opportunity.Aardvark__c")
        assert SOURCE.field_order("Opportunity.Zeta__c") < SOURCE.field_order("Case.Origin")


class TestLookups:
    def test_a_lookup_to_users_is_a_restricted_person(self) -> None:
        champion = _definitions(_items("Opportunity"))["Opportunity.Champion__c"]

        assert (champion.type, champion.visibility) == (AttributeType.PERSON, Visibility.RESTRICTED)

    def test_a_lookup_to_a_stored_kind_of_record_is_a_restricted_reference(self) -> None:
        parent = _definitions(_items("Opportunity"))["Opportunity.Parent_Case__c"]

        assert (parent.type, parent.visibility) == (AttributeType.REFERENCE, Visibility.RESTRICTED)

    def test_a_lookup_to_an_account_or_to_several_objects_is_no_attribute(self) -> None:
        found = _definitions(_items("Opportunity"))

        assert "Opportunity.Partner__c" not in found and "Opportunity.Related__c" not in found


# ------------------------------------------------------------------------------------------------- values

STANDARD = ["StageName", "ForecastCategoryName", "LeadSource", "Type", "Probability", "RecordTypeId"]


class TestRowValues:
    def test_a_row_carries_its_standard_values_by_qualified_name(self) -> None:
        row = {"Id": "006A", "StageName": "Negotiation", "ForecastCategoryName": "BestCase", "LeadSource": None,
               "Type": "New Business", "Probability": 60.0, "RecordTypeId": RENEWAL_TYPE}

        assert row_values("Opportunity", row, frozenset(), STANDARD) == {
            "Opportunity.StageName": "Negotiation", "Opportunity.ForecastCategoryName": "BestCase",
            "Opportunity.LeadSource": None, "Opportunity.Type": "New Business", "Opportunity.Probability": 60.0,
            "Opportunity.RecordTypeId": RENEWAL_TYPE}

    def test_a_row_from_a_query_that_did_not_ask_for_them_all_keeps_what_the_record_holds(self) -> None:
        # The reindex check selects a deal's stage, type and probability, not the rest.
        row = {"Id": "006A", "StageName": "Negotiation", "Type": "New Business", "Probability": 60.0}

        assert row_values("Opportunity", row, frozenset(), STANDARD) is None

    def test_with_custom_fields_asked_the_custom_ones_say_whether_the_row_was_asked(self) -> None:
        names = [*STANDARD, "Region__c"]

        assert row_values("Opportunity", {"Id": "006A", "StageName": "Negotiation"}, frozenset(), names) is None
        assert row_values("Opportunity", {"StageName": "Negotiation", "Region__c": None}, frozenset(), names) == {
            "Opportunity.StageName": "Negotiation", "Opportunity.Region__c": None}

    def test_a_lookup_is_stored_in_its_source_form(self) -> None:
        refs = {"Opportunity.Champion__c": AttributeType.PERSON, "Opportunity.Parent_Case__c": AttributeType.REFERENCE}
        row = {"Champion__c": "0055g00000AbCdEAAV", "Parent_Case__c": "5005g00000AbCdEAAV"}

        assert row_values("Opportunity", row, frozenset(), ["Champion__c", "Parent_Case__c"], refs) == {
            "Opportunity.Champion__c": "u:0055g00000AbCdEAAV", "Opportunity.Parent_Case__c": "x:5005g00000AbCdEAAV"}

    @pytest.mark.parametrize("empty", [None, ""])
    def test_an_empty_lookup_stays_empty(self, empty: str | None) -> None:
        refs = {"Opportunity.Champion__c": AttributeType.PERSON}

        assert row_values("Opportunity", {"Champion__c": empty}, frozenset(), ["Champion__c"], refs) == {
            "Opportunity.Champion__c": empty}


# ------------------------------------------------------------------------------------------------- the connector

class _Describes:
    async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
        fields = {"Opportunity": OPPORTUNITY_FIELDS, "Case": CASE_FIELDS, "Task": []}.get(sobject, [])
        return SalesforceResponse(success=True, data={"fields": fields, "recordTypeInfos": RECORD_TYPES},
                                  status_code=200)


def _connector(hidden: frozenset[str] = frozenset()) -> Any:  # noqa: ANN401
    from tests.unit.connectors.sources.test_salesforce_connector import _make_connector

    connector = _make_connector()
    connector.connector_id = CONN
    connector.data_source = _Describes()
    connector.config_service = InMemoryConfigService()
    connector.data_entities_processor.org_id = ORG
    connector._hidden_fields = AsyncMock(return_value=hidden)
    return connector


@pytest.fixture
def values_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.SALESFORCE}))


class TestConnector:
    async def test_a_field_hidden_from_a_reader_is_neither_registered_nor_asked_for(self, values_on) -> None:
        connector = _connector(hidden=frozenset({"opportunity.leadsource"}))
        await connector._load_attribute_fields("59.0")

        stored = {d.key for d in await GenerationalCatalogStore(connector.config_service).load(ORG)}
        assert f"{CONN}/Opportunity.StageName" in stored and f"{CONN}/Opportunity.LeadSource" not in stored
        soql = connector._with_attribute_fields("Opportunity", OPPORTUNITY_SOQL)
        assert "ForecastCategoryName" in soql and "RecordTypeId" in soql and "LeadSource" not in soql

    async def test_the_case_query_asks_for_its_standard_fields(self, values_on) -> None:
        connector = _connector()
        await connector._load_attribute_fields("59.0")

        soql = connector._with_attribute_fields("Case", CASE_SOQL)
        assert all(name in soql for name in ("Origin", "Reason", "IsEscalated", "RecordTypeId"))

    async def test_rights_that_cannot_be_read_save_nothing(self, values_on) -> None:
        connector = _connector()
        unread = RuntimeError("FieldPermissions unreadable")
        unread.__cause__ = SalesforceRequestFailed(503, "[]")
        connector._hidden_fields = AsyncMock(side_effect=unread)
        await connector._load_attribute_fields("59.0")

        assert await GenerationalCatalogStore(connector.config_service).load(ORG) == []
        assert not connector._attribute_fields_read

    async def test_a_deal_and_a_case_carry_their_standard_values(self, values_on) -> None:
        connector = _connector()
        await connector._load_attribute_fields("59.0")
        deal = connector._build_deal_record(SalesforceOpportunity.model_validate({
            "Id": "006A", "Name": "Renewal", "StageName": "Negotiation", "ForecastCategoryName": "BestCase",
            "LeadSource": "Web", "Type": None, "Probability": 60.0, "RecordTypeId": RENEWAL_TYPE,
            "Champion__c": "0055g00000AbCdEAAV", "Parent_Case__c": None,
        }))
        case = connector._build_case_record(SalesforceCase.model_validate({
            "Id": "500A", "CaseNumber": "1", "Origin": "Phone", "Reason": None, "IsEscalated": True,
            "RecordTypeId": MASTER_TYPE,
        }))

        assert deal.source_attributes == {
            f"{CONN}/Opportunity.StageName": "Negotiation", f"{CONN}/Opportunity.ForecastCategoryName": "BestCase",
            f"{CONN}/Opportunity.LeadSource": "Web", f"{CONN}/Opportunity.Probability": 60.0,
            f"{CONN}/Opportunity.RecordTypeId": RENEWAL_TYPE,
            f"{CONN}/Opportunity.Champion__c": "u:0055g00000AbCdEAAV",
        }
        assert case.source_attributes == {
            f"{CONN}/Case.Origin": "Phone", f"{CONN}/Case.IsEscalated": True, f"{CONN}/Case.RecordTypeId": MASTER_TYPE,
        }

    async def test_the_reindex_check_s_row_keeps_what_the_case_holds(self, values_on) -> None:
        connector = _connector()
        await connector._load_attribute_fields("59.0")
        case = connector._build_case_record(SalesforceCase.model_validate({"Id": "500A", "CaseNumber": "1"}))

        assert case.source_attributes is None

    def test_the_describe_item_of_the_record_type_carries_the_record_types(self) -> None:
        [item] = [i for i in _items("Opportunity", shown=None) if i["name"] == "RecordTypeId"]

        assert item[RECORD_TYPES_KEY] == RECORD_TYPES and item[SOBJECT_KEY] == "Opportunity"
