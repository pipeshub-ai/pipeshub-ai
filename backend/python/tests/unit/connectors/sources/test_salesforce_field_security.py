"""A field Salesforce hides from somebody who can read a record is in nothing PipesHub holds of that record.

One record serves all its readers, so its text, its attributes and what the model is told hold only the fields all of
them may see (field-level security). The steps, the content stream and the entities processor are real. Salesforce is an
in-memory org that answers only the fields a query selects, and knows who holds which permission set.
"""

from __future__ import annotations

import copy
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce.connector import (
    DEALS_SYNC_POINT_KEY,
    HIDDEN_FIELDS_SYNC_POINT_KEY,
    SalesforceConnector,
)
from app.connectors.sources.salesforce.soql_fields import (
    DROPPABLE,
    LENT,
    selected_fields,
)
from app.connectors.sources.salesforce.steps import STEPS
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.support.trash_store import LIVE, TrashStore
from tests.unit.connectors.sources.test_salesforce_restored_items import (
    DEAL,
    TASK,
    _Org,
    _Salesforce,
)

if TYPE_CHECKING:
    from collections.abc import Callable

CASE, PRODUCT, LINE = "500000000000001AAA", "01t000000000001AAA", "00k000000000001AAA"
ANA, BO, GUS = "005000000000001AAA", "005000000000002AAA", "005000000000003AAA"
KINDS = ("Opportunity", "Case", "Product2", "Contact")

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
    "Contact": {
        "Id": ("Contact ID", False), "Name": ("Full Name", False), "FirstName": ("First Name", False), "LastName": ("Last Name", False),
        "Email": ("Email", True), "Phone": ("Business Phone", True), "AccountId": ("Account ID", True), "Title": ("Title", True),
        "Department": ("Department", True), "Description": ("Contact Description", True), "LeadSource": ("Lead Source", True),
        "CreatedDate": ("Created Date", False), "LastModifiedDate": ("Last Modified Date", False),
    },
    "User": {"Id": ("User ID", False), "Name": ("Full Name", False), "Email": ("Email", False), "Title": ("Title", True)},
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
        self.no_object: set[str] = set()      # not there for the connected user
        self.right_after: dict[str, Callable[[], object]] = {}      # object -> what happens once, right after it is read
        self.cut_short: str | None = None      # the query that begins so says more rows follow, and no way to them
        self.feed: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.asked: list[str] = []

    def hide(self, field: str, name: str = "support") -> None:
        self.sets[name].shows.discard(field)

    def show(self, field: str, name: str = "support") -> None:
        self.sets[name].shows.add(field)

    def _rights(self, sobject: str, where: str) -> list[dict[str, Any]] | None:
        """The rows of the setup objects, each condition only when the query names it."""
        def named(field: str, person: str) -> bool:
            ids = re.search(rf"\b{field} IN \(([^)]*)", where)
            return ids is None or f"'{person}'" in ids.group(1)

        if sobject == "User" and "UserType IN" in where:
            return [{"Id": person, "UserType": "Standard"} for person in self.held if named("Id", person)]
        if sobject == "PermissionSetAssignment" and "Product2" not in where and "PermissionsViewAllData = true" not in where:
            return [
                {"AssigneeId": person, "PermissionSetId": name, "PermissionSet": {
                    "PermissionsViewAllData": self.sets[name].everything, "PermissionsActivitiesAccess": self.sets[name].activities}}
                for person, names in self.held.items() for name in names
                if named("AssigneeId", person)
                and not (self.sets[name].for_a_session and "HasActivationRequired = false" in where)
                and not (self.sets[name].expired and "ExpirationDate > 2" in where)
            ]
        if sobject == "ObjectPermissions":
            assert "PermissionsRead = true" in where
            return [{"ParentId": name, "SobjectType": kind} for name, held in self.sets.items() for kind in held.reads if f"'{kind}'" in where]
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
        self.right_after.pop(sobject, lambda: None)()
        if rows is not None:
            cut = bool(self.cut_short and q.startswith(self.cut_short))
            return SalesforceResponse(success=True, data={
                "records": rows[:-1] if cut else rows, "done": not cut, "totalSize": len(rows)})
        answer = super()._query(q, deleted=deleted)
        selected = [item.strip() for item in re.match(r"SELECT (.*?) FROM ", q).group(1).split(",")]
        answer.data["records"] = [self._only(selected, row) for row in answer.data["records"]]
        return answer

    @staticmethod
    def _only(selected: list[str], row: dict[str, Any]) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for item in selected:
            lookup, dot, name = item.partition(".")
            if not dot:
                found[item] = row.get(item)
            elif isinstance(row.get(lookup), dict):
                found.setdefault(lookup, {})[name] = row[lookup].get(name)
        return found

    def _matches(self, row: dict[str, Any], where: str) -> bool:
        """The cases of a deal's account, too."""
        of_the_account = re.fullmatch(r"AccountId IN \(SELECT AccountId FROM Opportunity WHERE Id='(\w+)'\)", where)
        if of_the_account:
            return bool(row.get("AccountId")) and row["AccountId"] == self.rows["Opportunity"][of_the_account.group(1)].get("AccountId")
        return super()._matches(row, where)

    async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
        if sobject in self.no_object:
            return SalesforceResponse(success=False, error="HTTP 404", status_code=404, message='[{"errorCode": "NOT_FOUND", "message": "no"}]')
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
        ana, bo = {"Name": "Ana Ruiz", "Email": "ana@example.com"}, {"Name": "Bo Lind", "Email": "bo@example.com"}
        self.org.add("Task", TASK, Subject="Call about the lawsuit", Description="They want to settle", Status="Open",
                     WhatId=DEAL, What={"Type": "Opportunity"}, Owner=ana, CreatedBy=bo)
        self.org.add("Case", CASE, CaseNumber="00001027", Subject="Leaking pump", Description="Serial number 4711", Status="New",
                     Priority="High", ContactId="003000000000001AAA", Contact={"Name": "Cy Ng", "Email": "cy@example.com"},
                     Owner=ana, CreatedBy=bo)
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

    async def text(self, external_id: str, connector: SalesforceConnector | None = None) -> str:
        """What is indexed of the record, as ``connector`` serves it (the one that syncs, unless given)."""
        record = await self.trash.processor.get_record_by_external_id(self.connector.connector_id, external_id)
        connector = connector or self.connector
        build = {DEAL: connector._process_deal_record, CASE: connector._process_case_record,
                 TASK: connector._process_task_record, PRODUCT: connector._process_product_record}[external_id]
        return (await build(record)).decode()

    async def said_of(self, external_id: str) -> str:
        """What the model is told about the record."""
        key = self.trash.row(external_id)["_key"]
        async with self.trash.provider.transaction() as tx_store:
            return (await tx_store.get_typed_records_batch([key]))[key].to_llm_context()

    def another_process(self) -> SalesforceConnector:
        """The same connector as another process holds it: with what that one remembers, and nothing of this one's."""
        other = copy.copy(self.connector)
        other._field_security, other._describes = None, {}
        return other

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

    async def test_the_email_of_a_contact_goes_by_the_right_to_see_it_on_contacts(self, world: _World) -> None:
        """The case names its contact, and nothing on the case itself is hidden."""
        await world.sync()
        assert "cy@example.com" in await world.said_of(CASE)

        world.org.hide("Contact.Email")
        await world.sync()

        case = world.stored(CASE)
        assert (case["reporterName"], case.get("reporterEmail")) == ("Cy Ng", None)
        assert "cy@example.com" not in await world.said_of(CASE)
        assert "Contact.Email" in world.notices()

    async def test_who_may_not_read_contacts_at_all_is_told_of_none_by_a_case(self, world: _World) -> None:
        world.org.sets["support"].reads.discard("Contact")
        world.org.feed[CASE] = [_changed("Contact"), _changed("Priority")]

        await world.sync()

        case = world.stored(CASE)
        assert (case.get("reporterName"), case.get("reporterEmail")) == (None, None)
        text = await world.text(CASE)
        assert "Contact after" not in text, "a change of the contact says its name"
        assert "Priority after" in text

    async def test_somebody_who_reads_no_cases_does_not_count_for_the_contact_of_a_case(self, world: _World) -> None:
        world.org.sets["warehouse"] = _Set(reads=("Product2",), activities=False)
        world.org.held[GUS] = ["warehouse"]

        await world.sync()

        assert world.stored(CASE)["reporterEmail"] == "cy@example.com"

    @pytest.mark.parametrize(("record", "holds"), [(CASE, "assigneeEmail"), (TASK, "assigneeEmail"), (CASE, "creatorEmail"), (TASK, "creatorEmail")])
    async def test_the_email_of_an_owner_goes_by_the_right_to_see_it_on_users(
        self, world: _World, monkeypatch: pytest.MonkeyPatch, record: str, holds: str,
    ) -> None:
        await world.sync()
        assert world.stored(record)[holds]

        monkeypatch.setitem(FIELDS["User"], "Email", ("Email", True))
        world.org.hide("User.Email")
        await world.sync()

        assert world.stored(record).get(holds) is None
        assert world.stored(record)["creatorName"] == "Bo Lind"

    async def test_an_object_the_connected_user_has_not_lends_a_case_nothing(self, world: _World) -> None:
        """Salesforce refuses such a query as a whole, so the cases would be missing."""
        world.org.no_object = {"Contact"}

        await world.connector.run_sync()

        case = world.stored(CASE)
        assert (case["recordName"], case.get("reporterName"), case.get("reporterEmail")) == ("Leaking pump", None, None)

    async def test_deals_come_in_where_the_connected_user_has_no_cases(self, world: _World) -> None:
        """A deal says the names of cases, so the rights on these are asked for it."""
        world.org.no_object = {"Case"}

        with pytest.raises(IncompleteSyncError, match="Case"):
            await world.connector.run_sync()

        assert world.stored(DEAL)["amount"] == 50000.0
        assert "discount" in await world.text(DEAL)

    async def test_a_deal_does_not_name_a_case_by_a_hidden_subject(self, world: _World) -> None:
        """The cases of its account, whose names the text of the deal says."""
        for sobject, record in (("Opportunity", DEAL), ("Case", CASE)):
            world.org.rows[sobject][record].update(AccountId="001000000000001AAA", Account={"Name": "Acme"})
        await world.sync()
        assert "Leaking pump" in await world.text(DEAL)
        world.trash.settle()

        world.org.hide("Case.Subject")
        await world.sync()

        assert world.read_again(DEAL), "though no field of the deal is hidden"
        text = await world.text(DEAL)
        assert "Leaking pump" not in text
        assert "Case 00001027" in text

    async def test_a_deal_does_not_name_a_case_where_a_reader_of_deals_may_read_no_cases(self, world: _World) -> None:
        for sobject, record in (("Opportunity", DEAL), ("Case", CASE)):
            world.org.rows[sobject][record].update(AccountId="001000000000001AAA", Account={"Name": "Acme"})
        await world.sync()
        assert "Leaking pump" in await world.text(DEAL)
        world.trash.settle()

        world.org.sets["support"].reads.discard("Case")
        await world.sync()

        assert world.read_again(DEAL)
        assert "Leaking pump" not in await world.text(DEAL)
        assert world.trash.row(CASE)["recordName"] == "Leaking pump", "whoever reads cases sees it"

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


class TestATextServedByAnotherProcess:
    """The indexer asks for the text of a record once, as soon as a sync sent it, and any process may answer: one with an
    older reading of the rights, too, while the step that sent the record still runs."""

    @staticmethod
    def indexer(world: _World, serves: SalesforceConnector) -> dict[str, str]:
        """What is indexed of each record from here on, by its id in Salesforce: the text ``serves`` gives at once."""
        indexed: dict[str, str] = {}
        producer = world.trash.processor.messaging_producer
        send, send_one = producer.send_messages.side_effect, producer.send_message.side_effect

        async def ask(key: str) -> None:
            row = next(r for r in world.trash.graph.collections[CollectionNames.RECORDS.value].values() if r["_key"] == key)
            if row["externalRecordId"] in (DEAL, CASE, TASK, PRODUCT):
                indexed[row["externalRecordId"]] = await world.text(row["externalRecordId"], serves)

        async def sent(topic: str, messages: list[tuple[str, dict[str, Any]]]) -> list[bool]:
            done = await send(topic, messages)
            for key, _ in messages:
                await ask(key)
            return done

        async def sent_one(topic: str, message: dict[str, Any], key: str | None = None) -> bool:
            done = await send_one(topic, message, key)
            await ask(key or message["payload"]["recordId"])
            return done

        producer.send_messages.side_effect, producer.send_message.side_effect = sent, sent_one
        return indexed

    @pytest.mark.parametrize(("field", "record", "said"), [
        ("Opportunity.Description", DEAL, "discount"), ("Case.Description", CASE, "4711"), ("Task.Description", TASK, "settle"),
        ("Product2.Description", PRODUCT, "to make"), ("Task.Subject", DEAL, "lawsuit"),
    ], ids=["deal", "case", "task", "product", "a task named by its deal"])
    async def test_what_is_hidden_since_is_in_no_text_indexed_after(self, world: _World, field: str, record: str, said: str) -> None:
        await world.sync()
        other = world.another_process()
        assert said in await world.text(record, other), "it remembers these rights for an hour"
        world.trash.settle()
        indexed = self.indexer(world, other)

        world.org.hide(field)
        await world.sync()

        assert said not in indexed[record]

    @pytest.mark.parametrize(("field", "record", "said"), [
        ("Opportunity.Description", DEAL, "discount"), ("Task.Subject", DEAL, "lawsuit"), ("Case.Description", CASE, "4711"),
    ], ids=["deal", "a task named by its deal", "case"])
    async def test_what_is_shown_again_is_in_the_text_indexed_then(self, world: _World, field: str, record: str, said: str) -> None:
        world.org.hide(field)
        await world.sync()
        other = world.another_process()
        assert said not in await world.text(record, other)
        world.trash.settle()
        indexed = self.indexer(world, other)

        world.org.show(field)
        await world.sync()

        assert said in indexed[record]

    async def test_a_record_built_there_for_a_reindex_lacks_it_too(self, world: _World) -> None:
        await world.sync()
        other = world.another_process()
        await world.text(DEAL, other)
        world.org.hide("Opportunity.Amount")
        await world.sync()

        record = await world.trash.processor.get_record_by_external_id(other.connector_id, DEAL)
        record.external_revision_id = "0"      # so that it is read again, not only sent
        await other.reindex_records([record])

        assert world.stored(DEAL).get("amount") is None

    async def test_a_full_sync_leaves_what_the_last_one_found(self, world: _World) -> None:
        """It clears the checkpoints first, and texts are asked for before it comes to the deals."""
        world.org.hide("Opportunity.Description")
        await world.sync()
        point = next(v for k, v in world.trash.graph.sync_points.items() if k.endswith(f"/{HIDDEN_FIELDS_SYNC_POINT_KEY}"))
        assert point["keepOnFullSync"] is True
        assert point["Opportunity"] == ["opportunity.description"]

    async def test_a_text_can_be_served_while_the_rights_cannot_be_read(self, world: _World) -> None:
        world.org.hide("Opportunity.Description")
        await world.sync()
        world.org.refused = {"PermissionSetAssignment": (503, "SERVER_UNAVAILABLE")}

        text = await world.text(DEAL, world.another_process())

        assert "discount" not in text
        assert "lawsuit" in text


class TestSomebodyWhoComesOrGoesBetweenTheLists:
    """Who can sign in is listed first, and what each person holds second."""

    @pytest.fixture
    async def settled(self, world: _World) -> _World:
        world.org.held[GUS] = ["sales"]
        await world.sync()
        world.trash.settle()
        world.notices()
        return world

    async def test_who_is_switched_off_takes_no_field_from_the_others(self, settled: _World) -> None:
        settled.org.right_after["User"] = lambda: settled.org.held.pop(GUS)

        await settled.sync()

        assert GUS not in settled.org.held
        assert (settled.trash.written, settled.trash.events) == ([], []), "nothing changed about the records, nor about the rights"
        assert settled.notices() == ""

    async def test_who_gets_a_first_set_after_the_second_list_counts_with_it(self, settled: _World) -> None:
        settled.org.sets["temp"] = _Set(shows=EVERY_FIELD - {"Opportunity.Amount"})
        settled.org.held[GUS] = []
        settled.org.right_after["PermissionSetAssignment"] = lambda: settled.org.held[GUS].append("temp")

        await settled.sync()

        deal = settled.stored(DEAL)
        assert (deal.get("amount"), deal["expectedRevenue"]) == (None, 25000.0)
        said = settled.notices()
        assert "Amount" in said
        assert "View Setup and Configuration" not in said

    async def test_a_list_that_lacks_the_sets_of_many_is_not_asked_for_them_one_by_one(self, settled: _World) -> None:
        settled.org.held |= {f"00500000000{n:04}AAA": [] for n in range(200)}
        settled.org.asked.clear()

        await settled.sync()

        assert settled.stored(DEAL).get("amount") is None
        assert not [q for q in settled.org.asked if "AssigneeId IN" in q]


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


def _logged_call() -> dict[str, Any]:
    return {
        "id": "0D5000000000009", "type": "CallLogPost", "actor": {"name": "Ana"}, "createdDate": "2024-05-02T10:00:00.000Z",
        "body": {"text": "Call Bo. He is cross"}, "header": {"messageSegments": [{"type": "EntityLink", "text": "Call Bo"}]},
        "capabilities": {"enhancedLink": {"title": "Call Bo", "description": "He is cross"}},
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
        world.org.feed[DEAL] = [_logged_call()]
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

    @pytest.mark.parametrize("record", [DEAL, CASE])
    async def test_calls_and_tasks_stay_out_where_a_reader_has_no_access_to_activities(self, world: _World, record: str) -> None:
        """They open the deal or case and no task, so they are not among the readers of tasks."""
        world.org.feed[record] = [_logged_call()]
        await world.sync()
        assert "Call Bo" in await world.text(record)
        world.trash.settle()

        world.org.sets["support"].activities = False
        await world.sync()

        assert world.read_again(record)
        text = await world.text(record)
        assert "Call Bo" not in text
        assert "cross" not in text
        assert "lawsuit" not in text, "the name of a task of the deal"
        assert world.trash.row(TASK)["recordName"] == "Call about the lawsuit", "whoever reads tasks sees it"

    @pytest.mark.parametrize("record", [DEAL, CASE])
    @pytest.mark.parametrize(("unseen", "out", "still"), [("Subject", "Call Bo", "He is cross"), ("Description", "He is cross", "Call Bo")])
    async def test_a_field_the_connected_user_may_not_see_stays_out_of_a_logged_call(
        self, world: _World, monkeypatch: pytest.MonkeyPatch, record: str, unseen: str, out: str, still: str,
    ) -> None:
        """Salesforce does not list it among the fields of a task then. Everybody who opens the record may see it."""
        monkeypatch.delitem(FIELDS["Task"], unseen)
        world.org.feed[record] = [_logged_call()]

        await world.sync()

        text = await world.text(record)
        assert out not in text
        assert still in text

    async def test_somebody_who_opens_no_deals_does_not_count_for_what_a_deal_says_of_its_tasks(self, world: _World) -> None:
        world.org.sets["warehouse"] = _Set(reads=("Product2",), shows=EVERY_FIELD - {"Task.Subject"})
        world.org.held[GUS] = ["warehouse"]

        await world.sync()

        assert "lawsuit" not in world.trash.row(TASK)["recordName"]
        assert "Call about the lawsuit" in await world.text(DEAL)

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
    assert asked("FieldPermissions") == 6, "five kinds of record, and the contact of a case"

    for record in (DEAL, CASE, TASK, PRODUCT):
        await world.text(record)
    assert asked("FieldPermissions") == 6, "the content is read under the same rights"


def test_the_connector_has_the_steps_this_file_makes_real() -> None:
    assert all(hasattr(SalesforceConnector, name) for name in ("_field_rights", "_sync_products", "_sync_sold_in_edges"))


def test_a_value_read_through_a_lookup_says_whose_field_it_is() -> None:
    """Of another object the record shows it only with that object's own right (``LENT``): one that is new here has to be
    looked at. These are not told to anybody, or have no right of their own: they place a record or are its name."""
    no_right = {
        "account.name", "what.name", "what.type", "product2.id", "product2.name", "linkedentity.type",
        "contentdocument.sharingprivacy", "contentdocument.ownerid",
    }
    read = {item.lower() for sobject, soql in STEPS for item in selected_fields(soql) if "." in item and not item.startswith("(")}
    assert read | {item for fields in DROPPABLE.values() for item in fields if "." in item} == set(LENT) | no_right
