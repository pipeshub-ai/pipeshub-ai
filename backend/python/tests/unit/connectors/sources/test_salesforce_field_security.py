"""A field Salesforce hides from somebody who can read a record is in nothing PipesHub holds of that record.

One record serves all its readers, so its text, its attributes and what the model is told hold only the fields all of
them may see (field-level security). The steps, the content stream and the entities processor are real. Salesforce is an
in-memory org that answers only the fields a query selects, and knows who holds which permission set.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce.connector import (
    DEALS_SYNC_POINT_KEY,
    SalesforceConnector,
)
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.support.trash_store import LIVE, TrashStore
from tests.unit.connectors.sources.test_salesforce_restored_items import (
    DEAL,
    TASK,
    _Org,
    _Salesforce,
)

CASE, PRODUCT, LINE = "500000000000001AAA", "01t000000000001AAA", "00k000000000001AAA"
ANA, BO, GUS = "005000000000001AAA", "005000000000002AAA", "005000000000003AAA"
KINDS = ("Opportunity", "Case", "Product2")

# The fields of each object as describe gives them: name -> (label, whether field-level security applies to it).
FIELDS: dict[str, dict[str, tuple[str, bool]]] = {
    "Opportunity": {
        "Id": ("Opportunity ID", False), "Name": ("Name", False), "AccountId": ("Account ID", True), "StageName": ("Stage", False),
        "Amount": ("Amount", True), "ExpectedRevenue": ("Expected Amount", True), "CloseDate": ("Close Date", False),
        "Probability": ("Probability (%)", True), "Type": ("Opportunity Type", True), "Description": ("Description", True),
        "NextStep": ("Next Step", True), "OwnerId": ("Owner ID", False), "IsWon": ("Won", False), "IsClosed": ("Closed", False),
        "CreatedDate": ("Created Date", False), "LastModifiedDate": ("Last Modified Date", False),
        "SystemModstamp": ("System Modstamp", False), "Margin__c": ("Margin", True),
    },
    "OpportunityLineItem": {
        "Id": ("Line Item ID", False), "OpportunityId": ("Opportunity ID", False), "Product2Id": ("Product ID", False),
        "Quantity": ("Quantity", True), "UnitPrice": ("Sales Price", True), "TotalPrice": ("Total Price", True),
        "IsDeleted": ("Deleted", False), "CreatedDate": ("Created Date", False), "LastModifiedDate": ("Last Modified Date", False),
    },
    "Case": {
        "Id": ("Case ID", False), "CaseNumber": ("Case Number", False), "Subject": ("Subject", True), "Status": ("Status", True),
        "Priority": ("Priority", True), "Type": ("Case Type", True), "Description": ("Description", True),
        "OwnerId": ("Owner ID", False), "AccountId": ("Account ID", True), "ContactId": ("Contact ID", True),
        "CreatedById": ("Created By ID", False), "CreatedDate": ("Opened Date", False),
        "LastModifiedDate": ("Last Modified Date", False), "SystemModstamp": ("System Modstamp", False), "IsClosed": ("Closed", False),
    },
    "Task": {
        "Id": ("Activity ID", False), "Subject": ("Subject", True), "Status": ("Status", True), "Priority": ("Priority", True),
        "ActivityDate": ("Due Date Only", True), "Description": ("Description", True), "WhoId": ("Name ID", True),
        "WhatId": ("Related To ID", True), "OwnerId": ("Assigned To ID", False), "TaskSubtype": ("Task Subtype", False),
        "CreatedById": ("Created By ID", False), "CreatedDate": ("Created Date", False),
        "LastModifiedDate": ("Last Modified Date", False), "SystemModstamp": ("System Modstamp", False),
    },
    "Product2": {
        "Id": ("Product ID", False), "Name": ("Product Name", False), "ProductCode": ("Product Code", True),
        "Description": ("Product Description", True), "Family": ("Product Family", True), "IsActive": ("Active", True),
        "StockKeepingUnit": ("Product SKU", True), "CreatedDate": ("Created Date", False),
        "LastModifiedDate": ("Last Modified Date", False), "SystemModstamp": ("System Modstamp", False),
    },
}
EVERY_FIELD = frozenset(f"{sobject}.{name}" for sobject, fields in FIELDS.items() for name in fields)


class _Set:
    """A permission set; every profile owns one."""

    def __init__(self, *, reads: tuple[str, ...] = KINDS, shows: frozenset[str] = EVERY_FIELD, everything: bool = False,
                 activities: bool = True, expired: bool = False, for_a_session: bool = False) -> None:
        self.reads, self.shows, self.everything = set(reads), set(shows), everything
        self.activities, self.expired, self.for_a_session = activities, expired, for_a_session


class _OrgWithRights(_Org):
    def __init__(self) -> None:
        super().__init__()
        self.sets = {"sales": _Set(), "support": _Set()}
        self.held = {ANA: ["sales"], BO: ["support"]}
        self.refused: dict[str, tuple[int, str]] = {}      # object -> (status, errorCode)
        self.undescribed: set[str] = set()
        self.cut_short: str | None = None      # the query that begins so says more rows follow, and no way to them
        self.feed: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.asked: list[str] = []

    def hide(self, field: str, name: str = "support") -> None:
        self.sets[name].shows.discard(field)

    def show(self, field: str, name: str = "support") -> None:
        self.sets[name].shows.add(field)

    def _rights(self, sobject: str, where: str) -> list[dict[str, Any]] | None:
        """The rows of the setup objects, each condition only when the query names it."""
        if sobject == "User" and "UserType IN" in where:
            return [{"Id": person, "UserType": "Standard"} for person in self.held]
        if sobject == "PermissionSetAssignment" and "Product2" not in where and "PermissionsViewAllData = true" not in where:
            return [
                {"AssigneeId": person, "PermissionSetId": name, "PermissionSet": {
                    "PermissionsViewAllData": self.sets[name].everything, "PermissionsActivitiesAccess": self.sets[name].activities}}
                for person, names in self.held.items() for name in names
                if not (self.sets[name].for_a_session and "HasActivationRequired = false" in where)
                and not (self.sets[name].expired and "ExpirationDate > 2" in where)
            ]
        if sobject == "ObjectPermissions":
            assert "PermissionsRead = true" in where
            return [{"ParentId": name, "SobjectType": kind} for name, held in self.sets.items() for kind in held.reads]
        if sobject == "FieldPermissions":
            assert "PermissionsRead = true" in where
            named = re.findall(r"'(\w+\.\w+)'", where)
            assert set(named) <= EVERY_FIELD, "as Salesforce writes them"
            return [{"ParentId": name, "SobjectType": field.split(".")[0], "Field": field}
                    for name, held in self.sets.items() for field in named
                    if field in held.shows and FIELDS[field.split(".")[0]][field.split(".")[1]][1]]
        return None

    def _query(self, q: str, *, deleted: bool) -> SalesforceResponse:
        self.asked.append(q)
        sobject = re.search(r" FROM (\w+)", q).group(1)
        if sobject in self.refused:
            status, code = self.refused[sobject]
            return SalesforceResponse(success=False, error=f"HTTP {status}", status_code=status,
                                      message=json.dumps([{"errorCode": code, "message": "no"}]))
        rows = self._rights(sobject, q.partition(" WHERE ")[2])
        if rows is not None:
            cut = bool(self.cut_short and q.startswith(self.cut_short))
            return SalesforceResponse(success=True, data={
                "records": rows[:-1] if cut else rows, "done": not cut, "totalSize": len(rows)})
        answer = super()._query(q, deleted=deleted)
        selected = [item.strip() for item in re.match(r"SELECT (.*?) FROM ", q).group(1).split(",")]
        answer.data["records"] = [
            {name.split(".")[0]: row.get(name.split(".")[0]) for name in selected} for row in answer.data["records"]
        ]
        return answer

    async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
        if sobject not in FIELDS or sobject in self.undescribed:
            return SalesforceResponse(success=False, error="HTTP 503", status_code=503, message="[]")
        return SalesforceResponse(success=True, status_code=200, data={"label": sobject, "fields": [
            {"name": name, "label": label, "permissionable": hideable, "custom": name.endswith("__c"),
             "relationshipName": name[:-2] if name.endswith("Id") and name != "Id" else None}
            for name, (label, hideable) in FIELDS[sobject].items()
        ]})

    async def record_feed_elements(self, record_group_id: str, version: str) -> SalesforceResponse:
        return SalesforceResponse(success=True, data={"elements": self.feed[record_group_id], "nextPageUrl": None})

    async def composite(self, version: str, data: dict[str, Any]) -> SalesforceResponse:
        parts = [{"referenceId": part["referenceId"], "httpStatusCode": 200,
                  "body": self._query(parse_qs(urlsplit(part["url"]).query)["q"][0], deleted=False).data}
                 for part in data["compositeRequest"]]
        return SalesforceResponse(success=True, data={"compositeResponse": parts})


class _World(_Salesforce):
    def __init__(self) -> None:
        super().__init__()
        self.org = _OrgWithRights()
        self.org.add("Opportunity", DEAL, Name="Big deal", StageName="Open", Amount=50000.0, ExpectedRevenue=25000.0,
                     Probability=50.0, Description="The board wants a discount", CloseDate="2024-09-01", OwnerId=ANA)
        self.org.add("Task", TASK, Subject="Call about the lawsuit", Description="They want to settle", Status="Open",
                     WhatId=DEAL, What={"Type": "Opportunity"})
        self.org.add("Case", CASE, CaseNumber="00001027", Subject="Leaking pump", Description="Serial number 4711", Status="New",
                     Priority="High", ContactId="003000000000001AAA", Contact={"Name": "Cy Ng", "Email": "cy@example.com"})
        self.org.add("Product2", PRODUCT, Name="Pump", ProductCode="P-1", StockKeepingUnit="SKU-9", IsActive=True,
                     Description="Costs us 12 to make")
        self.org.add("OpportunityLineItem", LINE, OpportunityId=DEAL, Product2Id=PRODUCT, Product2={"Id": PRODUCT, "Name": "Pump"},
                     Quantity=3.0, UnitPrice=17.0, TotalPrice=51.0)
        connector = self.connector
        connector.data_source = self.org
        for name in ("_field_rights", "_sync_products", "_sync_sold_in_edges"):
            vars(connector).pop(name, None)      # the real ones
        connector._fetch_standard_pricebook_prices = AsyncMock(return_value={})

    def stored(self, external_id: str) -> dict[str, Any]:
        """The record's own row and the row of its kind, as one."""
        row = self.trash.row(external_id)
        rows = dict(row)
        for collection in (CollectionNames.DEALS, CollectionNames.TICKETS, CollectionNames.PRODUCTS):
            rows.update(self.trash.graph.collections.get(collection.value, {}).get(row["_key"]) or {})
        return rows

    async def text(self, external_id: str) -> str:
        """What is indexed of the record."""
        record = await self.trash.processor.get_record_by_external_id(self.connector.connector_id, external_id)
        build = {DEAL: self.connector._process_deal_record, CASE: self.connector._process_case_record,
                 TASK: self.connector._process_task_record, PRODUCT: self.connector._process_product_record}[external_id]
        return (await build(record)).decode()

    def read_again(self, external_id: str) -> bool:
        """Whether the record's changed content was sent for indexing since ``settle``."""
        return (self.trash.row(external_id)["_key"], "updateRecord") in self.trash.events

    def line_items(self) -> list[dict[str, Any]]:
        return self.trash.graph.edges[CollectionNames.SOLD_IN.value]

    def notices(self) -> str:
        said = [call.args[0].message for call in self.connector._notify.await_args_list]
        self.connector._notify.reset_mock()
        return "\n".join(said)


async def _linked(store: TrashStore, record_ids: list[str]) -> list[str]:
    """As the stores answer ``filter_linked_record_ids``: the records that are still filed in a group."""
    return [r for r in record_ids if await store.get_edges_from_node(
        f"{CollectionNames.RECORDS.value}/{r}", CollectionNames.BELONGS_TO.value)]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    monkeypatch.setattr(TrashStore, "filter_linked_record_ids", _linked, raising=False)
    return _World()


# field -> (record, where its value is stored, what the text would say of it)
HELD = {
    "Opportunity.Amount": (DEAL, "amount", None),
    "Opportunity.ExpectedRevenue": (DEAL, "expectedRevenue", None),
    "Opportunity.Probability": (DEAL, "conversionProbability", None),
    "Opportunity.Description": (DEAL, None, "discount"),
    "Case.Subject": (CASE, None, "Leaking"),
    "Case.Description": (CASE, None, "4711"),
    "Case.Priority": (CASE, "priority", None),
    "Task.Subject": (TASK, None, "lawsuit"),
    "Task.Description": (TASK, None, "settle"),
    "Product2.Description": (PRODUCT, None, "to make"),
    "Product2.StockKeepingUnit": (PRODUCT, "sku", None),
    "Product2.IsActive": (PRODUCT, "isActive", None),
}


class TestWhoseRightsCount:
    @pytest.mark.parametrize("field", HELD)
    async def test_a_field_one_reader_may_not_see_is_held_for_nobody(self, world: _World, field: str) -> None:
        record, name, said = HELD[field]
        await world.sync()
        assert world.stored(record)[name] not in (None, "") if name else said in await world.text(record)

        other = _World()
        other.org.hide(field)
        await other.sync()

        if name:
            assert other.stored(record).get(name) is None
        everything = json.dumps(other.stored(record)) + await other.text(record)
        assert said is None or said not in everything
        assert field.split(".")[1] in other.notices()

    async def test_a_field_everybody_sees_is_held_and_nobody_is_told_anything(self, world: _World) -> None:
        await world.sync()

        deal = world.stored(DEAL)
        assert (deal["amount"], deal["expectedRevenue"]) == (50000.0, 25000.0)
        assert "discount" in await world.text(DEAL)
        assert world.notices() == ""

    async def test_the_sets_of_a_person_count_together(self, world: _World) -> None:
        """A small set that names no field takes nothing away, and one that shows the field gives it."""
        world.org.sets["small"] = _Set(reads=(), shows=frozenset(), activities=False)
        world.org.sets["amounts"] = _Set(reads=(), shows=frozenset({"Opportunity.Amount"}))
        world.org.held = {ANA: ["sales", "small"], BO: ["support", "amounts"]}
        world.org.hide("Opportunity.Amount")

        await world.sync()

        assert world.stored(DEAL)["amount"] == 50000.0

    async def test_somebody_who_reads_no_deals_does_not_count_for_deals(self, world: _World) -> None:
        world.org.sets["warehouse"] = _Set(reads=("Product2",), shows=frozenset({"Product2.Description"}))
        world.org.held[GUS] = ["warehouse"]

        await world.sync()

        assert world.stored(DEAL)["amount"] == 50000.0
        assert world.stored(PRODUCT).get("sku") is None, "but for products"

    async def test_view_all_data_reads_every_record_and_not_every_field(self, world: _World) -> None:
        world.org.sets["auditor"] = _Set(reads=(), shows=frozenset(), everything=True)
        world.org.held[GUS] = ["auditor"]

        await world.sync()

        assert world.stored(DEAL).get("amount") is None

    @pytest.mark.parametrize("over", [{"expired": True}, {"for_a_session": True}], ids=["expired", "only in a session"])
    async def test_a_set_that_is_not_in_force_shows_nothing(self, world: _World, over: dict[str, bool]) -> None:
        world.org.sets["lent"] = _Set(**over)
        world.org.held[BO].append("lent")
        world.org.hide("Opportunity.Amount")

        await world.sync()

        assert world.stored(DEAL).get("amount") is None

    async def test_a_line_item_is_read_with_its_deal(self, world: _World) -> None:
        """No right names line items themselves."""
        world.org.hide("OpportunityLineItem.UnitPrice")

        await world.sync()

        [line] = world.line_items()
        assert "unitPrices" not in line
        assert (line["quantities"], line["totalPrices"]) == ([3.0], [51.0])

    async def test_somebody_without_access_to_activities_does_not_count_for_tasks(self, world: _World) -> None:
        world.org.sets["identity"] = _Set(reads=(), shows=frozenset(), activities=False)
        world.org.held[GUS] = ["identity"]

        await world.sync()

        assert world.trash.row(TASK)["recordName"] == "Call about the lawsuit"

    async def test_the_contact_of_a_case_goes_with_its_lookup(self, world: _World) -> None:
        world.org.hide("Case.ContactId")

        await world.sync()

        case = world.stored(CASE)
        assert (case.get("reporterName"), case.get("reporterEmail")) == (None, None)

    async def test_without_a_licence_key_the_one_reader_gets_what_their_sign_in_sees(self, world: _World) -> None:
        world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
        world.org.hide("Opportunity.Amount")

        await world.sync()

        assert world.stored(DEAL)["amount"] == 50000.0
        assert not [q for q in world.org.asked if "FieldPermissions" in q]


class TestRightsThatChange:
    async def test_a_field_hidden_later_goes_with_the_next_sync_and_comes_back_when_shown(self, world: _World) -> None:
        """Nothing about the deal changes in Salesforce."""
        await world.sync()
        world.trash.settle()

        world.org.hide("Opportunity.Amount")
        await world.sync()
        assert world.stored(DEAL).get("amount") is None
        assert world.read_again(DEAL)
        assert "Amount" in world.notices()

        world.org.show("Opportunity.Amount")
        await world.sync()
        assert world.stored(DEAL)["amount"] == 50000.0

    async def test_the_records_are_written_again_once(self, world: _World) -> None:
        world.org.hide("Opportunity.Amount")
        await world.sync()
        world.trash.settle()
        world.notices()

        await world.sync()

        assert world.trash.written == []
        assert world.trash.events == []
        assert world.notices() == "", "told once"

    async def test_what_an_earlier_version_stored_is_taken_out(self, world: _World) -> None:
        """Its checkpoint names no hidden fields."""
        rights = world.connector._field_rights
        world.connector._field_rights = AsyncMock(return_value=(frozenset(), frozenset()))
        world.org.hide("Opportunity.Amount")
        world.org.hide("Task.Description")
        await world.sync()
        assert world.stored(DEAL)["amount"] == 50000.0
        point = next(v for k, v in world.trash.graph.sync_points.items() if k.endswith(f"/{DEALS_SYNC_POINT_KEY}"))
        assert "hiddenFields" not in point

        world.connector._field_rights = rights
        await world.sync()

        assert world.stored(DEAL).get("amount") is None
        assert point["hiddenFields"] == ["opportunity.amount", "task.description"]


    @pytest.mark.parametrize("kind", ["Opportunity.Amount", "Case.Priority", "Task.Status"])
    async def test_a_record_the_date_filter_leaves_out_by_now_is_written_again_too(self, world: _World, kind: str) -> None:
        """It was stored while inside the filter, and people read it until a full sync takes it out."""
        record, name = {"Opportunity.Amount": (DEAL, "amount"), "Case.Priority": (CASE, "priority"), "Task.Status": (TASK, "status")}[kind]
        end = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        world.config["filters"] = {"sync": {"values": {
            "modified": {"operator": "is_before", "type": "datetime", "value": {"start": None, "end": end}}}}}
        world.org.rows["Task"][TASK].update(WhatId=None, What=None)      # not read through its deal
        await world.sync()
        assert world.stored(record).get(name)
        for sobject, row_id in (("Opportunity", DEAL), ("Case", CASE), ("Task", TASK)):
            world.org.rows[sobject][row_id].update(LastModifiedDate="2025-06-01T10:00:00.000+0000")

        world.org.hide(kind)
        await world.sync()

        assert world.trash.where(record) == LIVE
        assert world.stored(record).get(name) is None

    async def test_one_a_full_sync_took_out_is_not_brought_back(self, world: _World) -> None:
        await world.sync()
        world.trash.graph.edges[CollectionNames.BELONGS_TO.value] = [
            e for e in world.trash.graph.edges[CollectionNames.BELONGS_TO.value]
            if not str(e.get("_from")).endswith(world.trash.row(DEAL)["_key"])]
        world.config["filters"] = {"sync": {"values": {"modified": {
            "operator": "is_after", "type": "datetime", "value": {"start": 1_900_000_000_000, "end": None}}}}}
        world.trash.settle()

        world.org.hide("Opportunity.Amount")
        await world.sync()

        assert DEAL not in world.trash.written


class TestRightsThatCannotBeRead:
    @pytest.fixture(params=["not supported", "forbidden", "no reader at all", "nobody else's sets"])
    def unreadable(self, request: pytest.FixtureRequest, world: _World) -> None:
        """What a user without View Setup and Configuration may get."""
        if request.param == "not supported":
            world.org.refused = {"FieldPermissions": (400, "INVALID_TYPE")}
        elif request.param == "forbidden":
            world.org.refused = {"PermissionSetAssignment": (403, "INSUFFICIENT_ACCESS")}
        elif request.param == "no reader at all":
            for held in world.org.sets.values():
                held.reads.clear()
        else:
            world.org.held[BO] = []

    async def test_every_field_that_can_be_hidden_stays_out_and_the_notice_names_the_right(
        self, world: _World, unreadable: None,
    ) -> None:
        await world.sync()

        deal, everything = world.stored(DEAL), ""
        for record in (DEAL, CASE, TASK, PRODUCT):
            everything += json.dumps(world.stored(record)) + await world.text(record)
        assert not [word for *_, word in HELD.values() if word and word in everything]
        assert (deal.get("amount"), deal.get("expectedRevenue"), world.stored(PRODUCT).get("sku")) == (None, None, None)
        assert (deal["recordName"], world.trash.row(CASE)["recordName"]) == ("Big deal", "Case 00001027")
        said = world.notices()
        assert "View Setup and Configuration" in said
        assert "hides these" not in said, "nothing is known about anybody's rights"

    async def test_the_fields_come_with_the_right(self, world: _World) -> None:
        world.org.refused = {"FieldPermissions": (400, "INVALID_TYPE")}
        await world.sync()

        world.org.refused = {}
        await world.sync()

        assert world.stored(DEAL)["amount"] == 50000.0
        assert world.trash.row(CASE)["recordName"] == "Leaking pump"

    async def test_a_list_salesforce_cuts_short_counts_as_unread(self, world: _World) -> None:
        """Who can sign in: more people follow, and no way to them. The one it leaves out may not see the amount."""
        world.org.hide("Opportunity.Amount")
        world.org.cut_short = "SELECT Id, Email, UserType FROM User"

        await world.sync()

        assert world.stored(DEAL).get("amount") is None
        assert "View Setup and Configuration" in world.notices()

    async def test_an_outage_changes_nothing_and_the_next_sync_goes_on(self, world: _World) -> None:
        await world.sync()
        world.trash.settle()
        world.org.hide("Opportunity.Amount")
        world.org.refused = {"FieldPermissions": (503, "SERVER_UNAVAILABLE")}

        with pytest.raises(IncompleteSyncError, match="Opportunity"):
            await world.connector.run_sync()
        assert world.trash.written == []
        assert world.stored(DEAL)["amount"] == 50000.0

        world.org.refused = {}
        await world.sync()
        assert world.stored(DEAL).get("amount") is None

    async def test_a_spent_allowance_stops_the_sync(self, world: _World) -> None:
        world.org.refused = {"FieldPermissions": (403, "REQUEST_LIMIT_EXCEEDED")}

        with pytest.raises(Exception) as stopped:
            await world.connector.run_sync()

        assert not isinstance(stopped.value, IncompleteSyncError)
        assert "API request allowance" in world.notices()

    async def test_an_object_nobody_described_yet_is_not_guessed_at(self, world: _World) -> None:
        """Describe says which fields can be hidden at all."""
        world.org.undescribed = {"Opportunity"}

        with pytest.raises(IncompleteSyncError, match=r"Opportunity .*503"):
            await world.connector.run_sync()

        assert world.trash.row(DEAL) is None
        assert world.trash.row(CASE) is not None


def _changed(*names: str, comment: str | None = None) -> dict[str, Any]:
    comments = [{"id": "0D7000000000001", "user": {"name": "Ana"}, "body": {"text": comment}}] if comment else []
    return {
        "id": "0D5000000000001", "type": "TrackedChange", "actor": {"name": "Ana"}, "createdDate": "2024-05-02T10:00:00.000Z",
        "body": {"text": None}, "capabilities": {
            "trackedChanges": {"changes": [{"fieldName": n, "oldValue": f"{n} before", "newValue": f"{n} after"} for n in names]},
            "comments": {"page": {"items": comments}}},
    }


class TestWhatADiscussionSays:
    async def test_a_change_of_a_hidden_field_stays_out_with_its_comments(self, world: _World) -> None:
        world.org.feed[DEAL] = [_changed("Amount", comment="That much?"), _changed("Stage", "Amount"), _changed("Next Step")]
        await world.sync()
        text = await world.text(DEAL)
        assert "Amount after" in text
        assert "That much?" in text

        world.org.hide("Opportunity.Amount")
        await world.sync()
        text = await world.text(DEAL)

        assert "Amount" not in text
        assert "That much?" not in text, "Salesforce does not show that post to who may not see the field"
        assert "Stage after" in text
        assert "Next Step after" in text

    async def test_a_hidden_field_that_only_the_discussion_names_brings_the_deal_in_again(self, world: _World) -> None:
        world.org.feed[DEAL] = [_changed("Next Step")]
        await world.sync()
        world.trash.settle()

        world.org.hide("Opportunity.NextStep")
        await world.sync()

        assert world.read_again(DEAL)
        assert "Next Step" not in await world.text(DEAL)

    @pytest.mark.parametrize(("name", "said"), [
        ("Opportunity Owner", True), ("Owner", True), ("Account Name", True), ("Opportunity Name", True),
        ("Margin", False),      # a custom field: its rights are not read
        ("Something else", False),
    ])
    async def test_a_field_is_known_by_the_names_salesforce_gives_it(self, world: _World, name: str, said: bool) -> None:
        world.org.feed[DEAL] = [_changed(name)]

        await world.sync()

        assert (f"{name} after" in await world.text(DEAL)) is said

    async def test_a_name_a_custom_field_shares_is_not_taken_for_the_standard_one(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setitem(FIELDS["Opportunity"], "Margin__c", ("Amount", True))
        world.org.feed[DEAL] = [_changed("Amount")]

        await world.sync()

        assert "Amount" not in await world.text(DEAL)

    @pytest.mark.parametrize(("hidden", "out", "still"), [
        ("Task.Subject", "Call Bo", "He is cross"), ("Task.Description", "He is cross", "Call Bo"),
    ])
    async def test_a_logged_call_says_what_its_task_says(self, world: _World, hidden: str, out: str, still: str) -> None:
        call = {"id": "0D5000000000009", "type": "CallLogPost", "actor": {"name": "Ana"}, "createdDate": "2024-05-02T10:00:00.000Z",
                "body": {"text": "Call Bo. He is cross"}, "header": {"messageSegments": [{"type": "EntityLink", "text": "Call Bo"}]},
                "capabilities": {"enhancedLink": {"title": "Call Bo", "description": "He is cross"}}}
        world.org.feed[DEAL] = [call]
        await world.sync()
        world.trash.settle()

        world.org.hide(hidden)
        await world.sync()

        assert world.read_again(DEAL), "though no field of the deal is hidden"
        text = await world.text(DEAL)
        assert out not in text
        assert still in text

        world.org.hide("Task.Subject")
        world.org.hide("Task.Description")
        await world.sync()
        text = await world.text(DEAL)
        assert "Call Bo" not in text
        assert "cross" not in text

    async def test_a_deal_does_not_name_its_tasks_by_a_hidden_subject(self, world: _World) -> None:
        await world.sync()
        assert "Call about the lawsuit" in await world.text(DEAL)

        world.org.hide("Task.Subject")
        await world.sync()

        assert "lawsuit" not in await world.text(DEAL)


async def test_the_rights_are_read_once_a_sync(world: _World) -> None:
    await world.sync()

    def asked(sobject: str) -> int:
        return len([q for q in world.org.asked if f"FROM {sobject} " in q])

    # One more reads who may open products, for the products themselves.
    assert asked("PermissionSetAssignment") == asked("ObjectPermissions") == 1
    assert asked("FieldPermissions") == 5

    for record in (DEAL, CASE, TASK, PRODUCT):
        await world.text(record)
    assert asked("FieldPermissions") == 5, "the content is read under the same rights"


def test_the_connector_has_the_steps_this_file_makes_real() -> None:
    assert all(hasattr(SalesforceConnector, name) for name in ("_field_rights", "_sync_products", "_sync_sold_in_edges"))
