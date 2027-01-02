"""Salesforce custom fields as catalog attributes: the map, the definitions pass, values from the record queries,
coverage, fail-closed visibility on the query side, the declaration and the guard that the engine names no Salesforce.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.attributes.kit import source_field_id
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce import custom_fields
from app.connectors.sources.salesforce.connector import (
    SalesforceCase,
    SalesforceOpportunity,
    SalesforceTask,
)
from app.connectors.sources.salesforce.custom_fields import (
    SOBJECT_KEY,
    SOURCE,
    row_values,
)
from app.connectors.sources.salesforce.declaration import SALESFORCE_DECLARATION
from app.connectors.sources.salesforce.soql_fields import with_fields
from app.connectors.sources.salesforce.steps import (
    CASE_SOQL,
    OPPORTUNITY_SOQL,
    TASK_SOQL,
)
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import encode_map
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from app.modules.attributes.definition import AttributeType, Cardinality, Visibility
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query import engine
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.connectors.attributes import salesforce_world
from tests.unit.modules.retrieval.test_record_query_attributes import (
    NOW,
    FakeProvider,
    q,
)
from tests.unit.modules.retrieval.test_record_query_attributes import (
    readable as readable,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

CONN = "conn-sf-1"
ORG = "org-sf-1"
# The standard fields the record queries select that are kept as attributes, open as nobody is hidden from them here
# (test_salesforce_standard_attributes.py has the rest).
SHOWN_STANDARD = frozenset({"Opportunity.StageName", "Opportunity.Type", "Opportunity.Probability"})
REGISTERED = salesforce_world.ATTRIBUTE_IDS | SHOWN_STANDARD


def _key(field_id: str) -> str:
    return f"{CONN}/{field_id}"


def _found() -> Any:  # noqa: ANN401
    return custom_fields.attribute_kit_for(CONN, "SALESFORCE").definitions(salesforce_world.DESCRIBE_FIELDS)


# ------------------------------------------------------------------------------------------------- the map

def test_only_custom_fields_of_a_filterable_type_are_attributes() -> None:
    found = _found()
    assert {source_field_id(d) for d in found.definitions} == salesforce_world.ATTRIBUTE_IDS


@pytest.mark.parametrize(("field_id", "type_", "cardinality"), [
    ("Opportunity.Region__c", AttributeType.ENUM, Cardinality.ONE),
    ("Opportunity.Modules__c", AttributeType.ENUM, Cardinality.MANY),
    ("Opportunity.Renewal__c", AttributeType.BOOL, Cardinality.ONE),
    ("Opportunity.Deal_Score__c", AttributeType.NUMBER, Cardinality.ONE),
    ("Opportunity.Margin__c", AttributeType.NUMBER, Cardinality.ONE),
    ("Opportunity.Go_Live__c", AttributeType.DATE, Cardinality.ONE),
    ("Case.SLA_Due__c", AttributeType.DATE, Cardinality.ONE),
    ("Opportunity.acme__Tier__c", AttributeType.KEYWORD, Cardinality.ONE),
    ("Task.Minutes__c", AttributeType.NUMBER, Cardinality.ONE),
])
def test_each_type_maps_to_its_value_kind(field_id: str, type_: AttributeType, cardinality: Cardinality) -> None:
    by_id = {source_field_id(d): d for d in _found().definitions}
    assert by_id[field_id].type is type_
    assert by_id[field_id].cardinality is cardinality


def test_the_key_is_the_qualified_api_name_and_the_label_is_the_label() -> None:
    by_id = {source_field_id(d): d for d in _found().definitions}
    region = by_id["Opportunity.Region__c"]
    assert region.key == _key("Opportunity.Region__c")
    assert region.label == "Region"
    assert region.aliases == ("Region__c",)


def test_one_label_on_two_api_names_and_one_api_name_on_two_objects_are_separate_keys() -> None:
    by_id = {source_field_id(d): d for d in _found().definitions}
    keys = {by_id[f].key for f in ("Opportunity.Region__c", "Opportunity.Sales_Region__c", "Case.Region__c")}
    assert len(keys) == 3
    assert {by_id[f].label for f in ("Opportunity.Region__c", "Opportunity.Sales_Region__c", "Case.Region__c")} == {
        "Region"}


def test_a_renamed_label_keeps_the_key() -> None:
    before = _found()
    after = custom_fields.attribute_kit_for(CONN, "SALESFORCE").definitions(
        salesforce_world.renamed(salesforce_world.DESCRIBE_FIELDS))
    assert [d.key for d in before.definitions] == [d.key for d in after.definitions]
    assert all(d.label.endswith("(renamed)") for d in after.definitions)


def test_a_deactivated_picklist_value_stays_an_option() -> None:
    by_id = {source_field_id(d): d for d in _found().definitions}
    assert ("APAC_Legacy", "APAC Legacy") in by_id["Opportunity.Region__c"].enum_values


def test_every_custom_field_is_restricted_until_field_grants_exist() -> None:
    found = _found()
    assert found.definitions
    assert all(d.visibility is Visibility.RESTRICTED and d.fails_closed for d in found.definitions)
    assert found.restricted == len(found.definitions)


@pytest.mark.parametrize("options", [7, "EMEA", {"value": "EMEA"}], ids=["number", "string", "object"])
def test_a_malformed_picklist_value_list_reads_as_no_options(options: Any) -> None:  # noqa: ANN401
    raw = {SOBJECT_KEY: "Case", "name": "Tier__c", "label": "Tier", "type": "picklist", "custom": True,
           "picklistValues": options}
    spec = SOURCE.field_spec(raw)
    assert spec is not None and spec.enum_values == ()


def test_a_field_of_an_object_whose_records_are_not_stored_is_not_an_attribute() -> None:
    account = {SOBJECT_KEY: "Account", "name": "Tier__c", "label": "Tier", "type": "string", "custom": True}
    assert SOURCE.field_spec(account) is None


def test_the_fetched_window_runs_object_by_object() -> None:
    order = [source_field_id(d).partition(".")[0] for d in _found().fetched.values()]
    assert order == sorted(order, key=custom_fields.SOBJECTS.index)


def test_a_describe_with_no_field_list_is_refused() -> None:
    with pytest.raises(ValueError):
        custom_fields.describe_items("Case", {"name": "Case"})


# ------------------------------------------------------------------------------------------------- values

def test_a_multi_select_is_split_and_names_are_qualified() -> None:
    row = {"Id": "006A", "Name": "Renewal", "Modules__c": "Billing;Search", "Region__c": "EMEA"}
    assert row_values("Opportunity", row, frozenset({"Opportunity.Modules__c"})) == {
        "Opportunity.Modules__c": ["Billing", "Search"], "Opportunity.Region__c": "EMEA"}


def test_a_row_with_no_custom_field_reads_as_not_asked_not_as_cleared() -> None:
    assert row_values("Case", {"Id": "500A", "Subject": "x"}, frozenset()) is None
    assert row_values("Case", {"Id": "500A", "Region__c": None}, frozenset()) == {"Case.Region__c": None}


def test_values_are_by_catalog_key_with_empties_left_out() -> None:
    found = _found()
    kit = custom_fields.attribute_kit_for(CONN, "SALESFORCE")
    first, second = (kit.values(r, found.fetched) for r in salesforce_world.ROWS[:2])
    assert first[_key("Opportunity.Modules__c")] == ["Billing", "Search"]
    # A value deleted from the picklist is kept as the row holds it.
    assert second == {_key("Opportunity.Region__c"): "LATAM", _key("Opportunity.Renewal__c"): False}


def test_with_fields_adds_to_the_outer_select_only() -> None:
    soql = "SELECT Id, (SELECT Id FROM Opportunities) FROM Account"
    assert with_fields(soql, ["Tier__c", "id"]) == "SELECT Id, (SELECT Id FROM Opportunities), Tier__c FROM Account"
    assert with_fields(soql, []) == soql
    assert with_fields("not soql", ["Tier__c"]) == "not soql"


# ------------------------------------------------------------------------------------------------- the connector

def _describe_payload(sobject: str) -> dict[str, Any]:
    fields = [{k: v for k, v in f.items() if k != SOBJECT_KEY}
              for f in salesforce_world.DESCRIBE_FIELDS if f[SOBJECT_KEY] == sobject]
    standard = {"Opportunity": OPPORTUNITY_SOQL, "Case": CASE_SOQL, "Task": TASK_SOQL}[sobject]
    select = standard[len("SELECT "):standard.index(" FROM ")].split(", ")
    for item in select:
        head, dot, _ = item.partition(".")
        name = f"{head}Id" if dot else head
        fields.append({"name": name, "label": name, "type": "string", "custom": False,
                       "relationshipName": head if dot else None})
    return {"name": sobject, "fields": fields}


class _Describes:
    def __init__(self, failing: frozenset[str] = frozenset(),
                 extra: dict[str, list[dict[str, Any]]] | None = None,
                 bare: frozenset[str] = frozenset()) -> None:
        self.failing = failing
        self.extra = extra or {}
        self.bare = bare
        self.asked: list[str] = []

    async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
        self.asked.append(sobject)
        if sobject in self.failing:
            return SalesforceResponse(success=False, error="HTTP 503", status_code=503)
        data = _describe_payload(sobject)
        if sobject in self.bare:
            data["fields"] = [f for f in data["fields"] if not f.get("custom")]
        data["fields"].extend(self.extra.get(sobject, ()))
        return SalesforceResponse(success=True, data=data, status_code=200)


def _connector(describes: _Describes) -> Any:  # noqa: ANN401
    from tests.unit.connectors.sources.test_salesforce_connector import _make_connector

    connector = _make_connector()
    connector.connector_id = CONN
    connector.data_source = describes
    connector.config_service = InMemoryConfigService()
    connector.data_entities_processor.org_id = ORG
    return connector


@pytest.fixture
def values_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.SALESFORCE}))


class TestDefinitionsPass:
    async def test_every_object_s_custom_fields_are_registered_from_the_describes(self, values_on) -> None:
        connector = _connector(_Describes())
        await connector._load_attribute_fields("59.0")
        stored = await GenerationalCatalogStore(connector.config_service).load(ORG)
        assert {d.key for d in stored} == {_key(f) for f in REGISTERED}
        assert connector._attribute_fields_read

    async def test_the_describes_are_shared_with_the_record_steps(self, values_on) -> None:
        describes = _Describes()
        connector = _connector(describes)
        await connector._load_attribute_fields("59.0")
        await connector._readable_soql("59.0", "Case", CASE_SOQL)
        assert sorted(describes.asked) == ["Case", "Opportunity", "Task"]

    async def test_one_unread_describe_saves_nothing(self, values_on) -> None:
        connector = _connector(_Describes(failing=frozenset({"Task"})))
        await connector._load_attribute_fields("59.0")
        assert await GenerationalCatalogStore(connector.config_service).load(ORG) == []
        assert not connector._attribute_fields_read
        assert connector._with_attribute_fields("Case", CASE_SOQL) == CASE_SOQL

    async def test_while_values_are_not_written_no_field_is_asked_for(self) -> None:
        connector = _connector(_Describes())
        await connector._load_attribute_fields("59.0")
        assert len(await GenerationalCatalogStore(connector.config_service).load(ORG)) == len(REGISTERED)
        assert connector._with_attribute_fields("Opportunity", OPPORTUNITY_SOQL) == OPPORTUNITY_SOQL

    async def test_every_other_connector_on_the_writers_list_leaves_salesforce_fields_unasked(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset(Connectors) - {Connectors.SALESFORCE})
        connector = _connector(_Describes())
        await connector._load_attribute_fields("59.0")
        assert connector._with_attribute_fields("Opportunity", OPPORTUNITY_SOQL) == OPPORTUNITY_SOQL
        assert not connector._values_owed("Opportunity")

    @staticmethod
    def _unmappable(monkeypatch: pytest.MonkeyPatch) -> None:
        """The map raises on a Task field: a describe whose optional metadata it cannot read."""
        spec = custom_fields.SalesforceAttributeSource.field_spec

        def field_spec(self: Any, raw: Any) -> Any:  # noqa: ANN401
            if raw.get(SOBJECT_KEY) == "Task":
                raise TypeError("unreadable field metadata")
            return spec(self, raw)

        monkeypatch.setattr(custom_fields.SalesforceAttributeSource, "field_spec", field_spec)

    async def test_a_describe_the_map_cannot_read_never_fails_the_sync(self, monkeypatch) -> None:
        self._unmappable(monkeypatch)
        connector = _connector(_Describes())
        await connector._load_attribute_fields("59.0")
        assert await GenerationalCatalogStore(connector.config_service).load(ORG) == []

    async def test_an_object_whose_describe_the_map_cannot_read_is_never_bare(self, values_on, monkeypatch) -> None:
        # Read as bare, its records' values would be cleared although its fields may all still exist.
        self._unmappable(monkeypatch)
        connector = _connector(_Describes())
        await connector._load_attribute_fields("59.0")
        assert not connector._attribute_fields_read and connector._attribute_bare == frozenset()
        task = connector._build_task_record(SalesforceTask.model_validate({"Id": "00TA", "Subject": "Call"}))
        assert task.source_attributes is None

    async def test_a_malformed_picklist_value_list_keeps_the_field(self, values_on) -> None:
        bad = {"name": "Tier__c", "label": "Tier", "type": "picklist", "custom": True, "picklistValues": 7}
        connector = _connector(_Describes(extra={"Task": [bad]}))
        await connector._load_attribute_fields("59.0")
        assert connector._attribute_fields_read
        assert "Task.Tier__c" in connector._attribute_fields

    async def test_the_record_queries_select_their_object_s_fetched_fields(self, values_on) -> None:
        connector = _connector(_Describes())
        await connector._load_attribute_fields("59.0")
        opp = connector._with_attribute_fields(
            "Opportunity", await connector._readable_soql("59.0", "Opportunity", OPPORTUNITY_SOQL))
        case = connector._with_attribute_fields("Case", await connector._readable_soql("59.0", "Case", CASE_SOQL))
        assert "Region__c" in opp and "acme__Tier__c" in opp and "Deal_Notes__c" not in opp
        assert "Escalation_Level__c" in case and "Deal_Score__c" not in case
        assert opp.endswith(" FROM Opportunity") and case.endswith(" FROM Case")


class TestRecordValues:
    async def _loaded(self) -> Any:  # noqa: ANN401
        connector = _connector(_Describes())
        await connector._load_attribute_fields("59.0")
        return connector

    async def test_a_deal_case_and_task_carry_their_values(self, values_on) -> None:
        connector = await self._loaded()
        deal = connector._build_deal_record(SalesforceOpportunity.model_validate(
            {"Id": "006A", "Name": "Renewal", "Region__c": "EMEA", "Modules__c": "Billing;Reports", "Margin__c": None}))
        case = connector._build_case_record(SalesforceCase.model_validate(
            {"Id": "500A", "CaseNumber": "1", "Escalation_Level__c": "L2", "Region__c": "AMER"}))
        task = connector._build_task_record(SalesforceTask.model_validate(
            {"Id": "00TA", "Subject": "Call", "Minutes__c": 12, "ActivityDate": "2026-01-15"}))
        assert deal.source_attributes == {_key("Opportunity.Region__c"): "EMEA",
                                          _key("Opportunity.Modules__c"): ["Billing", "Reports"]}
        assert case.source_attributes == {_key("Case.Escalation_Level__c"): "L2", _key("Case.Region__c"): "AMER"}
        assert task.source_attributes == {_key("Task.Minutes__c"): 12}
        assert task.due_date == 1768435200000

    async def test_a_row_read_without_custom_fields_keeps_what_the_record_holds(self, values_on) -> None:
        connector = await self._loaded()
        deal = connector._build_deal_record(SalesforceOpportunity.model_validate({"Id": "006A", "Name": "Renewal"}))
        assert deal.source_attributes is None

    async def test_every_value_empty_clears_what_the_record_holds(self, values_on) -> None:
        connector = await self._loaded()
        deal = connector._build_deal_record(SalesforceOpportunity.model_validate(
            {"Id": "006A", "Name": "Renewal", "Region__c": None, "Sales_Region__c": ""}))
        assert deal.source_attributes == {}

    async def test_an_object_left_with_no_custom_field_clears_what_its_records_hold(self, values_on) -> None:
        # Its last custom field removed, the object's query selects none and its rows carry none: the values the
        # records hold are for removed fields, so a write must clear them rather than keep them for ever.
        connector = _connector(_Describes(bare=frozenset({"Task"})))
        await connector._load_attribute_fields("59.0")
        task = connector._build_task_record(SalesforceTask.model_validate({"Id": "00TA", "Subject": "Call"}))
        assert task.source_attributes == {}
        deal = connector._build_deal_record(SalesforceOpportunity.model_validate({"Id": "006A", "Name": "Renewal"}))
        assert deal.source_attributes is None, "an object whose fields remain keeps the reindex check's answer"

    async def test_an_object_whose_fields_are_not_fetched_keeps_what_its_records_hold(self, values_on) -> None:
        # Task's fields sort past a full first chunk: the query asks for none of them on purpose, so a row without
        # them says nothing about the values the records hold.
        many = [{"name": f"Opportunity_Field_{i:03d}__c", "label": f"Opportunity field {i}", "type": "string",
                 "custom": True} for i in range(600)]
        connector = _connector(_Describes(extra={"Opportunity": many}))
        await connector._load_attribute_fields("59.0")
        assert not custom_fields.selected_fields(connector._attribute_fields, "Task")
        task = connector._build_task_record(SalesforceTask.model_validate({"Id": "00TA", "Subject": "Call"}))
        assert task.source_attributes is None

    async def test_a_record_whose_values_were_cleared_reads_unchanged_in_the_overlap(self, values_on) -> None:
        # A cleared map is stored as no field at all; read back it must equal the empty map, or every re-read row of
        # an object with no custom field would be written again on each incremental run.
        connector = _connector(_Describes(bare=frozenset({"Task"})))
        await connector._load_attribute_fields("59.0")
        connector._full_run_parents = None
        task = connector._build_task_record(SalesforceTask.model_validate(
            {"Id": "00TA", "Subject": "Call", "SystemModstamp": "2026-01-15T10:00:00.000+0000"}))
        stored = {"externalRevisionId": task.external_revision_id, "externalGroupId": task.external_record_group_id,
                  "recordName": task.record_name, "externalParentId": task.parent_external_record_id}
        assert task.external_revision_id
        assert connector._unchanged(stored, task)

    async def test_nothing_is_written_while_values_are_off(self) -> None:
        connector = await self._loaded()
        deal = connector._build_deal_record(SalesforceOpportunity.model_validate(
            {"Id": "006A", "Name": "Renewal", "Region__c": "EMEA"}))
        assert deal.source_attributes is None

    async def test_the_upsert_writes_the_map_itself(self, values_on) -> None:
        connector = await self._loaded()
        deal = connector._build_deal_record(SalesforceOpportunity.model_validate(
            {"Id": "006A", "Name": "Renewal", "Region__c": "EMEA"}))
        assert not entities.writes_claims(deal.connector_name)
        assert deal.to_arango_base_record()["sourceAttributes"] == encode_map(
            {_key("Opportunity.Region__c"): "EMEA"})


class TestCoverage:
    async def _states(self, *, complete: bool) -> dict[str, str]:
        connector = _connector(_Describes())
        await connector._load_attribute_fields("59.0")
        await connector._record_attribute_coverage(complete=complete, read=custom_fields.SOBJECTS)
        return await CoverageStore(connector.config_service).load(ORG, CONN)

    async def test_the_fetched_keys_are_indexed_after_a_complete_full_run(self, values_on) -> None:
        states = await self._states(complete=True)
        assert set(states) == {_key(f) for f in REGISTERED}
        assert set(states.values()) == {INDEXED}

    async def test_otherwise_every_key_is_building(self, values_on) -> None:
        assert set((await self._states(complete=False)).values()) == {BUILDING}

    async def test_no_coverage_is_written_while_values_are_off(self) -> None:
        assert await self._states(complete=True) == {}


class TestQueryLength:
    """REST answers 414 past 16,384 bytes of URI (and 431 past 16,384 of URI and headers): every record query the
    custom fields join must stay below it, or the whole step fails on every sync."""

    _URI_LIMIT = 16_384
    # The request line's path before the query, plus room for the headers (a bearer token among them).
    _OVERHEAD = len("/services/data/v68.0/query/?q=") + 2_000

    @classmethod
    def _fits(cls, soql: str) -> bool:
        return len(quote(soql, safe="")) + cls._OVERHEAD <= cls._URI_LIMIT

    @staticmethod
    def _many(sobject: str, count: int) -> list[dict[str, Any]]:
        return [{"name": f"{sobject}_Field_With_A_Fairly_Long_Name_{i:03d}__c", "label": f"{sobject} field {i}",
                 "type": "string", "custom": True} for i in range(count)]

    async def test_the_fetched_fields_fit_one_query_and_the_rest_read_building(self, values_on) -> None:
        connector = _connector(_Describes(extra={"Opportunity": self._many("Opportunity", 400)}))
        await connector._load_attribute_fields("59.0")
        opp = connector._with_attribute_fields(
            "Opportunity", await connector._readable_soql("59.0", "Opportunity", OPPORTUNITY_SOQL))
        assert self._fits(opp)
        selected = set(custom_fields.selected_fields(connector._attribute_fields, "Opportunity"))
        assert selected and all(name in opp for name in selected)
        left = [f"Opportunity.{f['name']}" for f in self._many("Opportunity", 400) if f["name"] not in selected]
        assert left
        await connector._record_attribute_coverage(complete=True, read=custom_fields.SOBJECTS)
        states = await CoverageStore(connector.config_service).load(ORG, CONN)
        assert {states[_key(fid)] for fid in left} == {BUILDING}
        assert {states[_key(f"Opportunity.{name}")] for name in selected} == {INDEXED}

    async def _pushed_out(self, *, coverage_down: bool = False) -> Any:  # noqa: ANN401
        """A scope whose keys are indexed, then a pass where fields added ahead push Region__c out of the query."""
        connector = _connector(_Describes())
        await connector._load_attribute_fields("59.0")
        await connector._record_attribute_coverage(complete=True, read=custom_fields.SOBJECTS)
        ahead = [{"name": f"AA_Field_With_A_Fairly_Long_Name_{i:03d}__c", "label": f"Added field {i}",
                  "type": "string", "custom": True} for i in range(400)]
        connector.data_source = _Describes(extra={"Opportunity": ahead})
        connector._describes = {}
        if not coverage_down:
            await connector._load_attribute_fields("59.0")
            return connector

        async def _down(*_: Any, **__: Any) -> None:  # noqa: ANN401
            raise ConnectionError("coverage store down")

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(CoverageStore, "update", _down)
            await connector._load_attribute_fields("59.0")
        return connector

    async def test_a_key_the_query_drops_loses_indexed_before_any_record_is_written(self, values_on) -> None:
        # The record writes replace each map without it, and the run can stop before it records coverage: the next
        # run must not read its values as current.
        connector = await self._pushed_out()
        assert "Region__c" not in custom_fields.selected_fields(connector._attribute_fields, "Opportunity")
        states = await CoverageStore(connector.config_service).load(ORG, CONN)
        assert states[_key("Opportunity.Region__c")] == BUILDING
        assert states[_key("Case.Escalation_Level__c")] == INDEXED, "a key still selected keeps indexed"

    async def test_a_failed_demotion_writes_no_values_so_nothing_is_dropped(self, values_on) -> None:
        connector = await self._pushed_out(coverage_down=True)
        assert not connector._attribute_fields_read, "no value was read, so no step may advance as if it were"
        assert all(connector._values_owed(sobject) for sobject in custom_fields.SOBJECTS)
        states = await CoverageStore(connector.config_service).load(ORG, CONN)
        assert states[_key("Opportunity.Region__c")] == INDEXED
        opp = connector._with_attribute_fields(
            "Opportunity", await connector._readable_soql("59.0", "Opportunity", OPPORTUNITY_SOQL))
        assert "__c" not in opp
        deal = connector._build_deal_record(SalesforceOpportunity.model_validate({"Id": "006A", "Name": "Renewal"}))
        assert deal.source_attributes is None, "the stored map, Region__c's value with it, is kept"

    async def test_a_task_backfill_splits_its_parents_so_each_query_fits(self, values_on) -> None:
        connector = _connector(_Describes(extra={"Task": self._many("Task", 400)}))
        await connector._load_attribute_fields("59.0")
        base = connector._with_attribute_fields("Task", await connector._readable_soql("59.0", "Task", TASK_SOQL))
        asked: list[str] = []

        async def _pages(api_version: str, q: str, queryAll: bool = False) -> AsyncIterator[list[Any]]:
            asked.append(q)
            yield []

        connector._soql_query_paginated = _pages
        parents = {f"001{i:015d}" for i in range(500)}
        async for _ in connector._get_updated_task("59.0", 1_000_000, base, parents):
            pass
        backfills = [q for q in asked if "WhatId IN" in q]
        assert backfills and all(self._fits(q) for q in backfills)
        assert set().union(*(set(re.findall(r"001\d{15}", q)) for q in backfills)) == parents

    async def test_without_custom_fields_a_backfill_still_asks_for_500_parents_at_once(self) -> None:
        connector = _connector(_Describes())
        asked: list[str] = []

        async def _pages(api_version: str, q: str, queryAll: bool = False) -> AsyncIterator[list[Any]]:
            asked.append(q)
            yield []

        connector._soql_query_paginated = _pages
        parents = {f"001{i:015d}" for i in range(501)}
        async for _ in connector._get_updated_task("59.0", 1_000_000, TASK_SOQL, parents):
            pass
        backfills = [q for q in asked if "WhatId IN" in q]
        assert sorted(len(re.findall(r"001\d{15}", q)) for q in backfills) == [1, 500]
        assert all(self._fits(q) for q in backfills)


# ------------------------------------------------------------------- hidden twin on the query side, for any reader

SF = "sf"
CONTEXT = EntityAccessContext(
    org_id="org", user_key="u", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({SF}),
    record_group_ids=frozenset(), app_names={SF: "Salesforce"},
)


def _view(world: tuple[list[dict[str, Any]], list[dict[str, Any]]], *,
          opened: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """What the query side holds for this world: the catalog an asker can see, and each record's stored row."""
    definitions, rows = world
    kit = custom_fields.attribute_kit_for(SF, "SALESFORCE")
    found = kit.definitions(definitions)
    defined = [dataclasses.replace(d, visibility=Visibility.RECORD) for d in found.definitions] if opened else list(
        found.definitions)
    stored = []
    for i, row in enumerate(rows):
        values = kit.values(row, found.fetched)
        stored.append({
            "_key": f"r{i:03d}", "recordName": f"Record {i}", "recordType": "DEAL", "connectorName": "SALESFORCE",
            "connectorId": SF, "recordGroupId": "g", "createdAt": NOW - i, "updatedAt": NOW - i,
            "people": [], "organizations": [], "links": [], "contentRev": "cr1",
            "sourceAttributes": encode_map(values) if values else None,
        })
    return attr.visible(defined, [SF]), stored


async def _answers(world: tuple[list[dict[str, Any]], list[dict[str, Any]]], readable: set[str], *,
                   opened: bool = False) -> str:
    visible, rows = _view(world, opened=opened)
    readable.clear()
    readable.update(r["_key"] for r in rows)
    out: dict[str, Any] = {"keys": sorted(visible), "labels": sorted(d.label for d in visible.values())}
    queries = [q(limit=50), q(where=[{"field": "record_type", "in": ["DEAL"]}], limit=0)]
    if opened:
        queries.append(q(where=[{"field": f"{SF}/Opportunity.Region__c", "missing": False}],
                         group_by={"field": f"{SF}/Opportunity.Region__c"}))
    for i, query in enumerate(queries):
        bound = attr.bind(query, visible)
        result = await engine.run_record_query(FakeProvider([dict(r) for r in rows]), CONTEXT, query,
                                               attributes=bound, people_and_companies=True)
        out[f"q{i}"] = {"total": result.total, "approximate": result.approximate, "unknown": result.unknown,
                        "value": result.value, "groups": [(g.key, g.count, g.value) for g in result.groups],
                        "rows": result.rows, "summaries": {k: repr(v) for k, v in result.attribute_summaries.items()}}
    if not opened:
        errors = []
        for fid in sorted(salesforce_world.ATTRIBUTE_IDS | {"Opportunity.Missing__c"}):
            with pytest.raises(attr.UnknownAttribute) as raised:
                attr.bind(q(where=[{"field": f"{SF}/{fid}", "in": ["x"]}]), visible)
            errors.append(str(raised.value).replace(f"{SF}/{fid}", "<key>"))
        out["errors"] = errors
    return json.dumps(out, sort_keys=True, default=str)


async def test_a_reader_sees_nothing_of_a_restricted_custom_field(readable: set[str]) -> None:
    world = (salesforce_world.DESCRIBE_FIELDS, salesforce_world.ROWS)
    twin = salesforce_world.twin(world, salesforce_world.ATTRIBUTE_IDS)
    base = await _answers(world, readable)
    assert base == await _answers(twin, readable)
    for word in ("EMEA", "LATAM", "Gold", "Billing", "Region__c", "Deal Score", "twin"):
        assert word not in base
    # A restricted key and a key that does not exist answer one error text.
    assert len(set(json.loads(base)["errors"])) == 1


async def test_the_twin_does_see_a_change_once_the_fields_are_opened(readable: set[str]) -> None:
    world = (salesforce_world.DESCRIBE_FIELDS, salesforce_world.ROWS)
    twin = salesforce_world.twin(world, salesforce_world.ATTRIBUTE_IDS)
    assert await _answers(world, readable, opened=True) != await _answers(twin, readable, opened=True)


# ------------------------------------------------------------------------------------- declaration and guards

def test_the_declaration_validates_and_names_no_custom_field() -> None:
    text = SALESFORCE_DECLARATION.validate()
    assert SALESFORCE_DECLARATION.version >= 1
    assert SOURCE.declaration() is SALESFORCE_DECLARATION
    assert "__c" not in text


def test_the_connector_publishes_the_declaration() -> None:
    connector = _connector(_Describes())
    assert connector.connector_declaration() is SALESFORCE_DECLARATION


_APP = Path(__file__).resolve().parents[4] / "app"
#: The engine: the kit, the attribute modules, the record index, the record query and the stores' shared query code.
_ENGINE = ("connectors/core/attributes", "modules/attributes", "modules/record_index", "modules/retrieval/record_query",
           "services/graph_db/common")


def _salesforce_mentions(text: str) -> set[str]:
    tree = ast.parse(text)
    # A docstring may name Salesforce as an example; only code can branch on it.
    docstrings = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    out = set()
    for node in ast.walk(tree):
        if id(node) in docstrings:
            continue
        if isinstance(node, ast.Attribute) and node.attr == "SALESFORCE":
            out.add("SALESFORCE")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "salesforce" in node.value.lower():
            out.add(node.value)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            out.update(n for n in names if "salesforce" in n.lower())
    return out


def test_the_engine_gained_no_salesforce_branch() -> None:
    offenders = {str(p.relative_to(_APP)): sorted(found) for root in _ENGINE for p in sorted((_APP / root).rglob("*.py"))
                 if (found := _salesforce_mentions(p.read_text(encoding="utf-8")))}
    assert not offenders


def test_the_salesforce_guard_catches_a_planted_branch() -> None:
    planted = ('"""Salesforce is only an example here."""\nimport app.connectors.sources.salesforce\n'
               "if c == Connectors.SALESFORCE or c == 'salesforce':\n    pass\n")
    assert _salesforce_mentions(planted) == {"SALESFORCE", "salesforce", "app.connectors.sources.salesforce"}


class _Org:
    """The partial-sync fake with describes that carry the world's custom fields."""

    @staticmethod
    def make(**kw: Any) -> Any:  # noqa: ANN401
        from tests.unit.connectors.sources.test_salesforce_partial_sync import (
            _FakeSalesforce,
        )

        class _Fake(_FakeSalesforce):
            async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
                if sobject in custom_fields.SOBJECTS:
                    return SalesforceResponse(success=True, data=_describe_payload(sobject), status_code=200)
                return await super().sobject_describe(api_version, sobject)

        return _Fake(**kw)


async def _full_sync(fake: Any, checkpoints: frozenset[str] = frozenset(), *,  # noqa: ANN401
                     points: dict[str, Any] | None = None, config: Any = None,  # noqa: ANN401
                     prepare: Any = None) -> Any:  # noqa: ANN401
    """A sync through the partial-sync harness; ``checkpoints``: the record steps that already have one; ``points``:
    stored sync points by key; ``config``: the config store, to carry coverage over from an earlier run; ``prepare``:
    called with the connector before the run."""
    from unittest.mock import AsyncMock, MagicMock

    from tests.unit.connectors.sources.test_salesforce_partial_sync import (
        NOW_MS,
        _run,
    )
    from tests.unit.connectors.sources.test_salesforce_partial_sync import (
        _connector as _sync_connector,
    )

    connector = _sync_connector(fake, [])
    if checkpoints or points:
        async def _point(key: str) -> dict[str, Any]:
            if points and key in points:
                return points[key]
            return {"lastSyncTimestamp": NOW_MS - 3_600_000} if key in checkpoints else {}

        connector.records_sync_point.read_sync_point = AsyncMock(side_effect=_point)
        connector.data_entities_processor.full_sync_running = MagicMock(return_value=False)
    connector.connector_id = CONN
    connector.config_service = config or InMemoryConfigService()
    connector.data_entities_processor.org_id = ORG
    if prepare is not None:
        prepare(connector)
    with contextlib.suppress(IncompleteSyncError):
        await _run(connector)
    return connector


async def test_a_full_sync_selects_the_fields_and_marks_them_indexed(values_on) -> None:
    fake = _Org.make()
    connector = await _full_sync(fake)
    case_queries = [q for q in fake.queries if " FROM Case" in q]
    assert case_queries and all("Escalation_Level__c" in q for q in case_queries)
    states = await CoverageStore(connector.config_service).load(ORG, CONN)
    assert states and set(states.values()) == {INDEXED}


async def test_a_sync_that_could_not_read_cases_leaves_every_key_building(values_on) -> None:
    connector = await _full_sync(_Org.make(fail=("Case", 503, "SERVER_UNAVAILABLE")))
    states = await CoverageStore(connector.config_service).load(ORG, CONN)
    assert states and set(states.values()) == {BUILDING}


async def test_a_run_whose_cases_and_tasks_read_from_their_checkpoints_leaves_every_key_building(values_on) -> None:
    # No deals checkpoint makes the run a full one for deals; cases and tasks still page from their own checkpoints, so
    # an unchanged case or task is not read again with its custom fields.
    connector = await _full_sync(_Org.make(), checkpoints=frozenset({"cases", "tasks"}))
    states = await CoverageStore(connector.config_service).load(ORG, CONN)
    assert states and set(states.values()) == {BUILDING}


def _full_sync_running(connector: Any) -> None:  # noqa: ANN401
    from unittest.mock import MagicMock

    connector.data_entities_processor.full_sync_running = MagicMock(return_value=True)


async def test_a_full_sync_whose_checkpoint_reset_failed_leaves_every_key_building(values_on) -> None:
    # The steps page from the checkpoints the reset left behind, so older cases and tasks are not read again.
    connector = await _full_sync(_Org.make(), checkpoints=frozenset({"cases", "tasks"}), prepare=_full_sync_running)
    states = await CoverageStore(connector.config_service).load(ORG, CONN)
    assert states and set(states.values()) == {BUILDING}


async def test_a_full_sync_whose_checkpoints_were_cleared_marks_the_keys_indexed(values_on) -> None:
    connector = await _full_sync(_Org.make(), prepare=_full_sync_running)
    states = await CoverageStore(connector.config_service).load(ORG, CONN)
    assert states and set(states.values()) == {INDEXED}


# ---------------------------------------------------------------- values that a run could not read


class _UndescribedOrg:
    """The partial-sync fake whose describes of the attribute objects fail: the records sync, their values cannot."""

    @staticmethod
    def make(**kw: Any) -> Any:  # noqa: ANN401
        from tests.unit.connectors.sources.test_salesforce_partial_sync import (
            _FakeSalesforce,
        )

        class _Fake(_FakeSalesforce):
            async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
                if sobject in custom_fields.SOBJECTS:
                    return SalesforceResponse(success=False, error="HTTP 503", status_code=503)
                return await super().sobject_describe(api_version, sobject)

        return _Fake(**kw)


def _saved_points(connector: Any) -> set[str]:  # noqa: ANN401
    return {c.args[0] for c in connector.records_sync_point.update_sync_point.await_args_list}


async def test_a_run_that_could_not_read_the_values_keeps_the_deal_case_and_task_cursors(values_on) -> None:
    connector = await _full_sync(_UndescribedOrg.make())
    assert not connector._attribute_fields_read
    assert not _saved_points(connector) & {"deals", "cases", "tasks"}


async def test_while_values_are_off_an_unread_describe_moves_the_cursors_as_before() -> None:
    connector = await _full_sync(_UndescribedOrg.make())
    assert {"deals", "cases", "tasks"} <= _saved_points(connector)


async def test_a_row_in_the_overlap_whose_values_were_never_saved_is_written(values_on) -> None:
    connector = await TestRecordValues()._loaded()
    connector._full_run_parents = None  # an incremental run
    deal = connector._build_deal_record(SalesforceOpportunity.model_validate(
        {"Id": "006A", "Name": "Renewal", "Region__c": "EMEA", "LastModifiedDate": "2026-01-01T00:00:00.000+0000"}))
    stored = {"externalRevisionId": deal.external_revision_id, "externalGroupId": deal.external_record_group_id,
              "recordName": deal.record_name, "externalParentId": deal.parent_external_record_id}

    assert not connector._unchanged(stored, deal)
    assert connector._unchanged({**stored, "sourceAttributes": encode_map(deal.source_attributes)}, deal)
    # A run that reads no values compares as before.
    deal.source_attributes = None
    assert connector._unchanged(stored, deal)


async def _indexed_then(failing: frozenset[str], read: frozenset[str]) -> dict[str, str]:
    """Every fetched key indexed by a complete run, then a run whose describes of ``failing`` could not be read and whose
    steps of ``read`` ran to the end."""
    first = _connector(_Describes())
    await first._load_attribute_fields("59.0")
    await first._record_attribute_coverage(complete=True, read=custom_fields.SOBJECTS)
    assert set((await CoverageStore(first.config_service).load(ORG, CONN)).values()) == {INDEXED}
    second = _connector(_Describes(failing=failing))
    second.config_service = first.config_service
    await second._load_attribute_fields("59.0")
    await second._record_attribute_coverage(complete=False, read=read)
    return await CoverageStore(first.config_service).load(ORG, CONN)


async def test_a_run_that_read_no_values_demotes_every_stored_key(values_on) -> None:
    states = await _indexed_then(frozenset({"Task"}), frozenset(custom_fields.SOBJECTS))
    assert states and set(states.values()) == {BUILDING}


async def test_a_failed_step_keeps_no_earlier_indexed_for_its_object_s_keys(values_on) -> None:
    states = await _indexed_then(frozenset(), frozenset({"Opportunity", "Task"}))
    assert {k for k, v in states.items() if v == BUILDING} == {k for k in states if k.split("/", 1)[-1].startswith("Case.")}
    assert any(k.split("/", 1)[-1].startswith("Opportunity.") and v == INDEXED for k, v in states.items())


# ------------------------------------------------- a run that ends early, a task backfill without values, a cut read


def _key_object(key: str) -> str:
    return key.split("/", 1)[-1].split(".", 1)[0]


async def _indexed_store() -> Any:  # noqa: ANN401
    first = await _full_sync(_Org.make())
    assert set((await CoverageStore(first.config_service).load(ORG, CONN)).values()) == {INDEXED}
    return first.config_service


async def test_a_run_that_stops_in_the_case_step_drops_the_case_and_task_keys_to_building(values_on) -> None:
    config = await _indexed_store()
    with pytest.raises(Exception) as raised:
        await _full_sync(_Org.make(fail=("Case", 401, "INVALID_SESSION_ID")), config=config)
    assert not isinstance(raised.value, IncompleteSyncError)
    states = await CoverageStore(config).load(ORG, CONN)
    assert {_key_object(k) for k, v in states.items() if v == BUILDING} == {"Case", "Task"}
    assert {_key_object(k) for k, v in states.items() if v == INDEXED} == {"Opportunity"}


async def test_a_run_without_values_that_stops_in_the_permission_step_demotes_every_key(values_on) -> None:
    config = await _indexed_store()

    async def _raise_permissions(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
        raise RuntimeError("permission step failed")

    def _failing_permissions(connector: Any) -> None:  # noqa: ANN401
        connector._sync_permissions_edges = _raise_permissions

    with pytest.raises(RuntimeError, match="permission step failed"):
        await _full_sync(_UndescribedOrg.make(), config=config, prepare=_failing_permissions)
    states = await CoverageStore(config).load(ORG, CONN)
    assert states and set(states.values()) == {BUILDING}


async def test_a_coverage_failure_in_the_cleanup_keeps_the_run_s_own_error(values_on, monkeypatch) -> None:
    from app.connectors.sources.salesforce.connector import SalesforceConnector

    async def _broken(self: Any, **_k: Any) -> None:  # noqa: ANN401
        raise ValueError("coverage store down")

    monkeypatch.setattr(SalesforceConnector, "_record_attribute_coverage", _broken)
    with pytest.raises(Exception) as raised:
        await _full_sync(_Org.make(fail=("Case", 401, "INVALID_SESSION_ID")))
    assert not isinstance(raised.value, ValueError)


@pytest.mark.parametrize("cause", ["values_unread", "query_cut"])
async def test_a_task_step_that_left_values_or_rows_unread_keeps_its_parents_owed(values_on, cause: str) -> None:
    from app.connectors.sources.salesforce.connector import OWED_BACKFILL_SYNC_POINT_KEY

    if cause == "values_unread":
        fake = _UndescribedOrg.make()
    else:
        base = _Org.make()

        class _CutTasks(type(base)):
            def _answer(self, q: str) -> SalesforceResponse:
                answer = super()._answer(q)
                if " FROM Task" in q and answer.success:
                    return SalesforceResponse(success=True, data={"records": [], "done": False, "totalSize": 400})
                return answer

        fake = _CutTasks()
    from tests.unit.connectors.sources.test_salesforce_partial_sync import _reading

    def _read_tasks(connector: Any) -> None:  # noqa: ANN401
        connector._sync_tasks = _reading([], "tasks")

    owed = {OWED_BACKFILL_SYNC_POINT_KEY: {"Task": ["006OLD"], "ContentVersion": []}}
    connector = await _full_sync(fake, checkpoints=frozenset({"deals", "cases", "tasks"}), points=owed,
                                 prepare=_read_tasks)
    settled = [c.args[1] for c in connector.records_sync_point.update_sync_point.await_args_list
               if c.args[0] == OWED_BACKFILL_SYNC_POINT_KEY]
    assert not any(point.get("Task") == [] for point in settled)
    assert "tasks" not in _saved_points(connector)


async def test_a_task_step_that_read_its_values_settles_its_parents(values_on) -> None:
    from app.connectors.sources.salesforce.connector import OWED_BACKFILL_SYNC_POINT_KEY

    owed = {OWED_BACKFILL_SYNC_POINT_KEY: {"Task": ["006OLD"], "ContentVersion": []}}
    connector = await _full_sync(_Org.make(), checkpoints=frozenset({"deals", "cases", "tasks"}), points=owed)
    settled = [c.args[1] for c in connector.records_sync_point.update_sync_point.await_args_list
               if c.args[0] == OWED_BACKFILL_SYNC_POINT_KEY]
    assert any(point.get("Task") == [] for point in settled)


class _CutCasesOrg:
    @staticmethod
    def make() -> Any:  # noqa: ANN401
        base = _Org.make()

        class _Fake(type(base)):
            def _answer(self, q: str) -> SalesforceResponse:
                answer = super()._answer(q)
                if " FROM Case" in q and answer.success:
                    return SalesforceResponse(success=True, data={"records": [], "done": False, "totalSize": 400})
                return answer

        return _Fake()


async def test_a_full_sync_whose_case_query_was_cut_indexes_no_key(values_on) -> None:
    connector = await _full_sync(_CutCasesOrg.make())
    states = await CoverageStore(connector.config_service).load(ORG, CONN)
    assert states and set(states.values()) == {BUILDING}
    assert "cases" not in _saved_points(connector)


async def test_a_cut_case_read_drops_only_the_case_keys_of_an_indexed_scope(values_on) -> None:
    config = await _indexed_store()
    await _full_sync(_CutCasesOrg.make(), checkpoints=frozenset({"deals", "cases", "tasks"}), config=config)
    states = await CoverageStore(config).load(ORG, CONN)
    assert {_key_object(k) for k, v in states.items() if v == BUILDING} == {"Case"}
