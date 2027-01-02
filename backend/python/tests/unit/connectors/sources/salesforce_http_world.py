"""Salesforce behind HTTP, for what happens when the line, the sign-in or the rights of the connected account fail.

Everything of PipesHub is real: the connector with all its sync steps, its REST client and retry policy, and the entities
processor, over an in-memory store. Salesforce is an in-memory org that answers each request as the account whose session
the request carries. A test can fail any request (``trouble``), end a session or renew it from elsewhere (``sign_in``), and
take rights from an account (``rights``, ``may_not_read``, ``sees``). A full sync ends with what the platform does after it.
Renewals are a stand-in's, or those of the platform's own service (``Renewals``).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import httpx

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.base.token_service import oauth_service
from app.connectors.core.base.token_service.oauth_service import OAuthToken
from app.connectors.core.base.token_service.token_refresh_service import (
    TokenRefreshService,
)
from app.connectors.sources.salesforce import connector as connector_module
from app.connectors.sources.salesforce.connector import SalesforceConnector
from app.connectors.sources.salesforce.soql_fields import selected_fields
from app.connectors.sources.salesforce.steps import STEPS, USER_SOQL
from app.connectors.sources.salesforce.sync_notices import CHATTER_NEEDS_VIEW_ALL
from app.ee.permission_sync import salesforce as access_module
from app.services.graph_db.common.full_sync_unlink import (
    FULL_SYNC_EDGE_COLLECTIONS,
    TRACKED_COLLECTIONS,
)
from app.sources.client.http import address_guard
from app.sources.client.resilience import ResiliencePolicy
from app.sources.client.salesforce.salesforce import SalesforceResponse
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support import trash_store
from tests.support.eventually import until
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.trash_store import TrashStore, TrashWorld
from tests.unit.connectors.sources.test_salesforce_people_and_companies import (
    _Store as _PeopleStore,
)
from tests.unit.connectors.sources.test_salesforce_private_files import _OrgWithMarks

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    import pytest

    from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
    from app.models.entities import AppRole, AppUser

CONNECTOR_ID = "salesforce-1"
DAY_MS = 24 * 60 * 60 * 1000
CONFIG = f"/services/connectors/{CONNECTOR_ID}/config"
ORG, ANOTHER_ORG = "00D000000000001AAA", "00D000000000002AAA"
# The connected admin, and everybody else who signs in to Salesforce.
ADMIN = "005000000000001AAA"
PEOPLE = {f"00500000000000{n}AAA": f"rep{n}@example.com" for n in range(2, 9)}
REP, ANOTHER_REP = list(PEOPLE)[:2]
# What the admin has besides rights: a role under another one, and a group.
SALES, HEAD, TEAM = "00E000000000001AAA", "00E000000000002AAA", "00G000000000001AAA"
ACME, DEALS = "001000000000001AAA", [f"0060000000000{n:02}AAA" for n in range(1, 13)]
DEAL, CASE, TASK, PRODUCT = DEALS[0], "500000000000001AAA", "00T000000000001AAA", "01t000000000001AAA"
PLAN, SCAN = "069000000000001AAA", "069000000000002AAA"  # the documents
DEAL_FILE, CASE_FILE = f"{PLAN}-{DEAL}", f"{SCAN}-{CASE}"
PRODUCTS = "org-1-product"  # the group that products take their access from
# What an account holds: permissions, and the objects of which it has "View All". Salesforce gives Query All Files only
# along with View All Data, which goes with Read on every object.
SEES_ALL = frozenset({"ViewAllData", "ViewAllUsers", "ViewSetup", "ViewRoles", "QueryAllFiles"})
SHARED = ("Account", "Contact", "Lead", "Opportunity", "Case", "Task")
VIEW_ALL_ON_EACH = frozenset({*SHARED, "ViewAllUsers", "ViewSetup", "ViewRoles"})
# What is there only for an account with one of these permissions, also about itself: objects, and fields of a user.
ONLY_WITH = {
    "ViewSetup": (
        {"PermissionSetAssignment", "PermissionSet", "Profile", "ObjectPermissions", "UserRole"}, {"ProfileId", "UserRoleId"},
    ),
    "ViewRoles": ({"UserRole"}, {"UserRoleId"}),
}

# Fields the connector asks for outside its steps' own queries, and the objects its lookups point at.
MORE_FIELDS = {
    "OpportunityLineItem": ("Product2Id", "TotalPrice"), "Product2": ("Description",), "Case": ("Description",),
}
POINTS_AT = {
    "AccountId": "Account", "ContactId": "Contact", "ConvertedContactId": "Contact", "OpportunityId": "Opportunity",
    "Product2Id": "Product2",
}

_CHILD_ROWS = re.compile(r"\(\s*SELECT [^()]*\)\s*,?\s*(?=[^()]* FROM )")
_IS = re.compile(r"(\w+) ?= ?'(\w+)'")


# What Salesforce says to somebody without View All Data who lists posts, or the answers to them.
NO_POSTS_LISTED = {
    "FeedItem": "Implementation restriction: FeedItem requires a filter by Id",
    "FeedComment": "Implementation restriction: directly querying FeedComment is only supported for admin users in version "
                   "23.0 and higher.",
}


@dataclass
class Asked:
    """A request Salesforce got, and the status it answered with (None: no answer)."""

    method: str
    path: str
    soql: str
    token: str
    status: int | None = None


def refused(status: int, code: str, message: str = "no") -> httpx.Response:
    """An error as Salesforce's REST API answers it."""
    return httpx.Response(status, json=[{"errorCode": code, "message": message}])


def day_spent() -> httpx.Response:
    return refused(403, "REQUEST_LIMIT_EXCEEDED", "TotalRequests Limit exceeded.")


def too_many_at_once() -> httpx.Response:
    return refused(403, "REQUEST_LIMIT_EXCEEDED", "ConcurrentPerOrgLongTxn Limit exceeded.")


class Salesforce(_OrgWithMarks):
    """The org, and its REST API."""

    page = 5  # rows

    def __init__(self) -> None:
        super().__init__()
        # How many days later it is than today.
        self.days = 0
        self.products_open = True
        # The sessions it accepts, and whose they are.
        self.sessions: dict[str, str] = {}
        self.rights: dict[str, frozenset[str]] = {ADMIN: SEES_ALL}
        # By account: the objects it may not read, and the ids it sees of what it does not see all of.
        self.may_not_read: dict[str, set[str]] = defaultdict(set)
        # The fields of a user that are hidden from everybody.
        self.hidden_fields: set[str] = set()
        self.sees: dict[str, set[str]] = defaultdict(set)
        self.access: dict[tuple[str, str], str] = {}
        # What its permission sets and its permissions on objects held with the last request, and how often that changed.
        self._held: dict[tuple[str, str], object] = {}
        self._changes: dict[tuple[str, str], int] = defaultdict(int)
        # Its delete log: when each record was deleted, whether or not it was restored since. It is so much behind, and
        # names a record, as queryAll does, only to who could see it.
        self.deleted_at: dict[str, str] = {}
        self.log_lag = timedelta()
        # Then queryAll finds no deleted record any more, and the log still names them.
        self.bin_emptied = False
        self.asked: list[Asked] = []
        # What goes wrong with the n-th request, counted from 1.
        self.trouble: Callable[[int, Asked], httpx.Response | Exception | Awaitable[None] | None] = lambda _n, _asked: None
        self._account = ADMIN
        self._started = 0
        self._cursors: list[tuple[str, list[dict[str, Any]]]] = []  # each with the account whose list it is
        self._fill()

    def _fill(self) -> None:
        everybody = {ADMIN: "admin@example.com", **PEOPLE}
        for user_id, email in everybody.items():
            self.add("User", user_id, Email=email, FirstName="A", LastName=email, IsActive=True, UserType="Standard",
                     ProfileId="00e000000000001AAA")
        self.rows["User"][ADMIN]["UserRoleId"] = SALES
        self.add("UserRole", SALES, Name="Sales", DeveloperName="Sales", ParentRoleId=HEAD)
        self.add("UserRole", HEAD, Name="Head", DeveloperName="Head")
        self.add("Group", TEAM, Name="Team", DeveloperName="Team", Type="Regular", GroupMembers={"records": [
            {"Id": f"011{user_id[3:]}", "UserOrGroupId": user_id, "UserOrGroup": {"Email": everybody[user_id]}}
            for user_id in (ADMIN, REP)]})
        acme = {"AccountId": ACME, "Account": {"Name": "Acme"}}
        self.add("Account", ACME, Name="Acme")
        self.add("Contact", "003000000000001AAA", FirstName="Cy", LastName="Ng", Email="cy@acme.example", **acme)
        self.add("Lead", "00Q000000000001AAA", FirstName="Di", LastName="Oh", Email="di@else.example", Status="Open")
        self.add("Product2", PRODUCT, Name="Pump", ProductCode="P-1", IsActive=True)
        for deal in DEALS:
            self.add("Opportunity", deal, Name=f"Deal {deal[13:15]}", StageName="Open", OwnerId=ADMIN, **acme)
        self.add("OpportunityLineItem", "00k000000000001AAA", OpportunityId=DEAL, Product2Id=PRODUCT,
                 Product2={"Id": PRODUCT, "Name": "Pump"}, Quantity=3.0, UnitPrice=17.0, TotalPrice=51.0)
        self.add("Case", CASE, CaseNumber="00001", Subject="Leaking pump", Status="New", **acme)
        self.add("Task", TASK, Subject="Call", Status="Open", WhatId=DEAL, What={"Type": "Opportunity"})
        self.add_file(PLAN, "plan.pdf", DEAL, "Opportunity")
        self.add_file(SCAN, "scan.pdf", CASE, "Case", owner=ANOTHER_REP)
        for person in PEOPLE:
            for record in (ACME, CASE, TASK, *DEALS):
                self.access[person, record] = "Read"

    def add_file(self, document: str, name: str, record: str, record_type: str, *, owner: str = ADMIN) -> None:
        """A file is linked to its owner as well, and for all users who see the record."""
        super().add_file(document, name, record, record_type)
        self.rows["ContentDocumentLink"][f"{document}-{record}"]["Visibility"] = "AllUsers"
        self.rows["ContentDocument"][document].update(OwnerId=owner, SharingPrivacy="N")
        self.share_file(document, owner)

    def start_session(self, account: str) -> str:
        """Ends the ones this account had before."""
        self._started += 1
        token = f"session-{self._started}"
        self.sessions = {**{t: a for t, a in self.sessions.items() if a != account}, token: account}
        return token

    # --- its REST API --------------------------------------------------------------------------------------------

    async def handle(self, request: httpx.Request) -> httpx.Response:
        asked = Asked(
            request.method, request.url.path, request.url.params.get("q", ""),
            request.headers["Authorization"].removeprefix("Bearer "),
        )
        self.asked.append(asked)
        answer = self.trouble(len(self.asked), asked)
        if inspect.isawaitable(answer):
            answer = await answer
        self._date_rights()
        await asyncio.sleep(0)  # so that requests sent together are under way together
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            answer = self._answer(asked, request)
        asked.status = answer.status_code
        return answer

    def _answer(self, asked: Asked, request: httpx.Request) -> httpx.Response:
        if asked.token not in self.sessions:
            return refused(401, "INVALID_SESSION_ID", "Session expired or invalid")
        self._account = self.sessions[asked.token]
        return self._serve(asked.path.partition("/v59.0/")[2].strip("/"), asked.soql, request.url.params, request.content)

    def _serve(self, path: str, soql: str, params: Mapping[str, str], body: bytes) -> httpx.Response:
        if path in ("query", "queryAll"):
            return self._rest(self._query(soql, deleted=path == "queryAll"))
        if path.startswith("query/"):  # the next page; the same cursor can be asked again, in any session of its account
            cursor, _, start = path.removeprefix("query/").partition("-")
            if self._cursors[int(cursor)][0] != self._account:
                return refused(400, "INVALID_QUERY_LOCATOR", "invalid query locator")
            return httpx.Response(200, json=self._page(int(cursor), int(start)))
        if path == "tooling/query":
            return httpx.Response(200, json={"records": [], "done": True, "size": 0})
        if path == "limits":
            return httpx.Response(200, json={})
        if path == "composite":
            return httpx.Response(200, json={"compositeResponse": [self._part(p) for p in json.loads(body)["compositeRequest"]]})
        if path.endswith("/feed-elements"):
            return httpx.Response(200, json={"elements": [], "nextPageUrl": None})
        if path.endswith("/VersionData"):
            return httpx.Response(200, content=b"%PDF")
        _, sobject, what = path.split("/")
        if sobject in self.may_not_read[self._account]:
            return refused(404, "NOT_FOUND", "The requested resource does not exist")
        return self._described(sobject) if what == "describe" else self._deleted(sobject, params["start"], params["end"])

    def _part(self, part: dict[str, Any]) -> dict[str, Any]:
        """A query sent along with others: its answer fits on one page."""
        answer = self._query(parse_qs(urlsplit(part["url"]).query)["q"][0], deleted=False)
        body = {**answer.data, "done": True} if answer.success else json.loads(answer.message)
        return {"referenceId": part["referenceId"], "httpStatusCode": 200 if answer.success else answer.status_code, "body": body}

    def _rest(self, answer: SalesforceResponse) -> httpx.Response:
        if not answer.success:
            return httpx.Response(answer.status_code, text=answer.message)
        self._cursors.append((self._account, answer.data["records"]))
        return httpx.Response(200, json=self._page(len(self._cursors) - 1, 0))

    def _page(self, cursor: int, start: int) -> dict[str, Any]:
        rows, end = self._cursors[cursor][1], start + self.page
        more = {} if end >= len(rows) else {"nextRecordsUrl": f"/services/data/v59.0/query/{cursor}-{end}"}
        return {"records": rows[start:end], "done": not more, "totalSize": len(rows), **more}

    def _described(self, sobject: str) -> httpx.Response:
        """The fields the connector asks for. A lookup to an object the account may not read is left out."""
        queries = {**dict(STEPS), "User": USER_SOQL}
        asked = [item for item in selected_fields(queries.get(sobject, "SELECT Id FROM X")) if item[0] != "("]
        names = {f"{item.partition('.')[0]}Id" if "." in item else item for item in (*asked, *MORE_FIELDS.get(sobject, ()))}
        return httpx.Response(200, json={"label": sobject, "fields": [
            {"name": name, "label": name, "relationshipName": name.removesuffix("Id") or None, "custom": False}
            for name in sorted(names - self.hidden_fields) if POINTS_AT.get(name) not in self.may_not_read[self._account]
        ]})

    def _deleted(self, sobject: str, start: str, end: str) -> httpx.Response:
        if sobject == "ContentDocument":
            return refused(400, "INVALID_TYPE")  # not replicable
        covered = (datetime.fromisoformat(end) - self.log_lag).strftime("%Y-%m-%dT%H:%M:%S")
        gone = [
            {"id": record_id, "deletedDate": at} for record_id, at in self.deleted_at.items()
            if record_id in self.rows[sobject] and start[:19] <= at[:19] <= covered and self._sees(record_id)
        ]
        return httpx.Response(200, json={
            "deletedRecords": gone, "earliestDateAvailable": self.now(days=-15), "latestDateCovered": f"{covered}.000+0000",
        })

    # --- queries -------------------------------------------------------------------------------------------------

    def _query(self, q: str, *, deleted: bool) -> SalesforceResponse:
        rights, unreadable = self.rights.get(self._account, frozenset()), set(self.may_not_read[self._account])
        posts = re.search(r"\bFROM (FeedItem|FeedComment)\b(?! WHERE Id )", q)
        if posts and "ViewAllData" not in rights:
            return self._no("MALFORMED_QUERY", NO_POSTS_LISTED[posts.group(1)], q)
        missing = [(objects, fields) for right, (objects, fields) in ONLY_WITH.items() if right not in rights]
        unreadable |= set().union(*(objects for objects, _ in missing))
        for field in self.hidden_fields.union(*(fields for _, fields in missing)):
            if re.search(rf"\b{field}\b.* FROM User\b", q):
                return self._no("INVALID_FIELD", f"No such column '{field}' on entity 'User'.", q)
        if "Opportunity" in unreadable and " FROM Opportunities" in q:
            return self._no("INVALID_FIELD", "Didn't understand relationship 'Opportunities' in FROM part of query call.", q)
        for sobject in unreadable & set(re.findall(r"\bFROM (\w+)", q)):  # also one that only the condition asks
            return self._no("INVALID_TYPE", f"sObject type '{sobject}' is not supported.", q)
        for lookup in (name for name, target in POINTS_AT.items() if target in unreadable):
            if re.search(rf"\b({lookup}\b|{lookup.removesuffix('Id')}\.)", q):
                return self._no("INVALID_FIELD", f"No such column '{lookup}'.", q)
        asked_for = set(re.findall(r"\w+", q))
        q = _CHILD_ROWS.sub("", q)
        sobject = re.search(r" FROM (\w+)", q).group(1)
        where = q.partition(" WHERE ")[2]
        if sobject == "UserRecordAccess":
            rows = self._access_to(where)
        elif sobject == "UserPermissionAccess":
            names = ("ViewAllData", "ViewAllUsers", "ViewSetup", "QueryAllFiles")
            rows = [{f"Permissions{name}": name in rights for name in names}]
        elif sobject == "EntityDefinition":
            products = "ReadWrite" if self.products_open else "Private"
            rows = [{"QualifiedApiName": name, "InternalSharingModel": products} for name in ("Product2", "Pricebook2") if f"'{name}'" in where]
        elif sobject == "PermissionSetAssignment":
            rows = self._rights_held(where)
        elif sobject == "ObjectPermissions":
            rows = self._view_all_of(where)
        elif sobject == "GroupMember":
            rows = [{"Id": member["Id"], "GroupId": group["Id"], "SystemModstamp": "2027-01-01T00:00:00.000+0000"}
                    for group in self.rows["Group"].values() for member in group["GroupMembers"]["records"]
                    if member["UserOrGroupId"][:15] in where]
        else:
            rows = super()._query(q, deleted=deleted and not self.bin_emptied).data["records"]
            named = " IN (" in where or sobject == "ContentDocumentLink"  # Salesforce takes no other query of links
            rows = [r for r in rows if self._shown(sobject, r, named=named)]
            for row in rows:  # what it points at has an id and nothing else, where the account does not see that
                for field in ("What", "LinkedEntity"):
                    if row.get(field) and not self._sees(row[f"{field}Id"]):
                        row[field] = None
                if row.get("UserRoleId"):
                    row["UserRole"] = self.rows["UserRole"][row["UserRoleId"]]
            rows = [{name: value for name, value in row.items() if name in asked_for} for row in rows]
        rows = rows[:1] if q.endswith(" LIMIT 1") else rows
        return SalesforceResponse(success=True, data={"records": rows})

    @staticmethod
    def _no(code: str, why: str, q: str) -> SalesforceResponse:
        """Salesforce quotes the query before it says what is wrong with it."""
        message = f"\n{q}\n^\nERROR at Row:1:Column:1\n{why}"
        return SalesforceResponse(success=False, status_code=400, message=json.dumps([{"errorCode": code, "message": message}]))

    def _matches(self, row: dict[str, Any], where: str) -> bool:
        if "IsActive = false" in where:
            return not row["IsActive"]
        if "IsActive = true" in where and not row["IsActive"]:
            return False
        if "IsFrozen = true" in where:
            return bool(row["IsFrozen"])
        if "UserRoleId != null" in where and not row.get("UserRoleId"):
            return False
        named = [(row.get(field) or "", value) for field, value in _IS.findall(where)]
        return all(held[:15] == value[:15] for held, value in named) and super()._matches(row, where)

    def _shown(self, sobject: str, row: dict[str, Any], *, named: bool) -> bool:
        """Whether the account sees the row. A list of files leaves out those of other people, also where the account may
        open them, unless they are ``named`` in the query or the account has Query All Files."""
        rights, sees = self.rights.get(self._account, frozenset()), self.sees[self._account]
        if sobject in ("ContentVersion", "ContentDocument", "ContentDocumentLink"):
            document = row.get("ContentDocumentId", row["Id"])
            links = self.rows["ContentDocumentLink"].values()
            on = {link["LinkedEntityId"] for link in links if link["ContentDocumentId"] == document}
            own = self._account in {self.rows["ContentDocument"][document].get("OwnerId"), *on}
            if sobject == "ContentDocumentLink" and not (row["LinkedEntityId"] in self.rows["User"] or self._sees(row["LinkedEntityId"])):
                return False
            return "QueryAllFiles" in rights or own or document in sees or (
                named and any(map(self._sees, on - self.rows["User"].keys()))
            )
        return self._sees(row.get("OpportunityId") or row["Id"])

    def _sees(self, record_id: str) -> bool:
        """What is not shared record by record (roles, products while they are open) is there for who may read its object at
        all."""
        sobject = next((name for name, rows in self.rows.items() if record_id in rows), "")
        rights = self.rights.get(self._account, frozenset())
        if sobject == "User":
            return "ViewAllUsers" in rights or record_id in {self._account, *self.sees[self._account]}
        open_to_all = sobject not in SHARED and (self.products_open or sobject != "Product2")
        return sobject not in self.may_not_read[self._account] and (
            open_to_all or bool({"ViewAllData", sobject} & rights) or record_id in self.sees[self._account]
        )

    def _access_to(self, where: str) -> list[dict[str, Any]]:
        """Of a record the connected account does not see, and of a deleted one, there is no row at all."""
        person = _IS.search(where).group(2)
        ids = re.findall(r"'(\w+)'", where.partition(" IN ")[2])
        there = {row_id for rows in self.rows.values() for row_id, row in rows.items() if not row["IsDeleted"]}
        return [{"RecordId": i, "MaxAccessLevel": self.access.get((person, i), "None")}
                for i in ids if i in there and self._sees(i)]

    def _date_rights(self) -> None:
        for account, rights in self.rights.items():
            on_objects = rights.intersection(SHARED), frozenset(self.may_not_read[account])
            for what, held in (("PermissionSet", rights.difference(SHARED)), ("ObjectPermissions", on_objects)):
                if self._held.setdefault((account, what), held) != held:
                    self._held[account, what] = held
                    self._changes[account, what] += 1

    def _changed_at(self, account: str, what: str) -> str:
        at = datetime(2027, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=self._changes[account, what])
        return at.strftime("%Y-%m-%dT%H:%M:%S.000+0000")

    def _rights_held(self, where: str) -> list[dict[str, Any]]:
        people = {user: self.rights.get(user, frozenset()) for user in self.rows["User"]}
        if own := re.search(r"AssigneeId = '(\w{15})\w*'", where):
            return [{"Id": f"0Pa{user[3:]}", "PermissionSetId": f"0PS{user[3:]}", "PermissionSet": {
                "SystemModstamp": self._changed_at(user, "PermissionSet"),
            }} for user in people if user.startswith(own.group(1))]
        wanted = "ViewAllData" if "PermissionsViewAllData = true" in where else None  # else: who reads products, which all do
        return [{"AssigneeId": user} for user, held in people.items() if wanted is None or wanted in held]

    def _view_all_of(self, where: str) -> list[dict[str, Any]]:
        """The objects that the named permission sets give "View All" of, or what they give of any."""
        given = {user: held for user, held in self.rights.items() if f"0PS{user[3:]}" in where}
        if "PermissionsViewAllRecords" not in where:
            return [{"Id": f"110{user[3:]}", "SystemModstamp": self._changed_at(user, "ObjectPermissions")} for user in given]
        return [{"SobjectType": sobject} for held in given.values()
                for sobject in sorted({"Account", "Opportunity", "Case"} & held)]

    # --- what people do there ------------------------------------------------------------------------------------

    def set_deleted(self, record_id: str, *, deleted: bool) -> None:
        super().set_deleted(record_id, deleted=deleted)
        for row in self.with_what_goes_with(record_id):
            row["SystemModstamp"] = self.now()
            if deleted:
                self.deleted_at[row["Id"]] = self.now()

    def purge(self, record_id: str) -> None:
        """Deleted so long ago that neither the bin nor the delete log has it."""
        for row in list(self.with_what_goes_with(record_id)):
            for rows in self.rows.values():
                rows.pop(row["Id"], None)

    def share(self, record: str, person: str, level: str | None) -> None:
        self.access[person, record] = level or "None"

    def share_file(self, document: str, person: str) -> None:
        self.add("ContentDocumentLink", f"{document}-{person}", ContentDocumentId=document, LinkedEntityId=person,
                 LinkedEntity={"Type": "User"})

    def now(self, days: int = 0) -> str:
        return (datetime.now(timezone.utc) + timedelta(days=self.days + days)).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


class _Store(TrashStore):
    """With the organizations that stand for the accounts, which no other connector keeps, and what finds them and people."""

    get_existing_keys = _PeopleStore.get_existing_keys
    get_documents_paginated = _PeopleStore.get_documents_paginated
    delete_nodes_if = _PeopleStore.delete_nodes_if

    async def get_all_orgs(self, *, is_external: bool = False, raise_on_error: bool = False) -> list[dict[str, Any]]:
        return [dict(org) for org in await super().get_all_orgs() if bool(org.get("isExternal")) == is_external]

    async def batch_upsert_orgs(self, orgs: list[dict[str, Any]]) -> None:
        for org in orgs:
            self._s.upsert_node(CollectionNames.ORGS.value, dict(org))

    async def get_app_users(self, org_id: str, connector_id: str, *, raise_on_error: bool = False) -> list[AppUser]:
        """Active is who has a PipesHub account."""
        accounts = {user.email for user in await self.get_users(org_id)}
        return [person.model_copy(update={"is_active": person.email in accounts})
                for person in await super().get_app_users(org_id, connector_id)]

    async def get_app_role_by_external_id(
        self, connector_id: str, external_id: str, *, raise_on_error: bool = False,
    ) -> AppRole | None:
        """The processor gives the two in this order."""
        return await super().get_app_role_by_external_id(external_id, connector_id)

    async def get_edges_from_node_with_target_name(
        self, node_id: str, collection: str, *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        return await self.get_edges_from_node(node_id, collection)


class HttpWorld:
    """The connector signed in to ``Salesforce`` as the admin, and what PipesHub stored from it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.org = Salesforce()
        monkeypatch.setattr(trash_store, "TrashStore", _Store)
        self.trash = TrashWorld(CONNECTOR_ID)
        for email in ("admin@example.com", *PEOPLE.values()):
            self.trash.add_user(email)
        self.config = InMemoryConfigService()
        self.config.values = {
            CONFIG: {"auth": {"authType": "OAUTH", "oauthConfigId": "app-1"}, "credentials": {}},
            "/services/oauth/salesforce": [{"_id": "app-1", "config": {"instance_url": "https://acme.my.salesforce.com"}}],
        }
        for module in (connector_module, access_module):
            monkeypatch.setattr(module, "get_epoch_timestamp_in_ms", lambda: get_epoch_timestamp_in_ms() + self.org.days * DAY_MS)
        self.renewals = 0
        # What the token endpoint answers a renewal with, if not a new session.
        self.renewal_fails: Exception | None = None
        self.sign_in(ADMIN)
        self.refresh_service = MagicMock(refresh_now=self._renew, _perform_token_refresh=self._renew)
        startup = MagicMock(**{"get_token_refresh_service.side_effect": lambda: self.refresh_service})
        monkeypatch.setattr("app.connectors.core.base.token_service.startup_service.startup_service", startup)
        monkeypatch.setattr(connector_module, "startup_service", startup, raising=False)
        monkeypatch.setattr("app.ee.permission_sync.salesforce.notify_connector_permissions_changed", AsyncMock())
        for module in (address_guard, connector_module):
            monkeypatch.setattr(module, "guarded_async_client", self._client)
        self.connector = self._connector()

    def _client(self, **options: Any) -> httpx.AsyncClient:  # noqa: ANN401
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.org.handle), headers=options.get("headers"), follow_redirects=True,
        )

    def _connector(self) -> SalesforceConnector:
        connector = SalesforceConnector(
            logger=logging.getLogger("test.salesforce"), data_entities_processor=self.trash.processor,
            data_store_provider=self.trash.provider, config_service=self.config, connector_id=CONNECTOR_ID,
        )
        # Everybody may see every field; test_salesforce_field_security.py has the rights.
        async def field_rights(*_: object, **__: object) -> tuple[frozenset[str], frozenset[str]]:
            connector._field_security = (0, MagicMock(
                people_read=True, unread=False, tasks_ruled=False,
                open_to_all=AsyncMock(side_effect=lambda _: self.org.products_open)))
            return frozenset(), frozenset()
        connector._field_rights = field_rights
        connector._notify = AsyncMock()
        self.declared = connector.resilience
        if self.declared is not None:  # as many tries as the connector asks for, without the waits
            connector._resilience = ResiliencePolicy(max_retries=self.declared.max_retries, base_delay=0, max_delay=0)
        return connector

    async def start(self) -> HttpWorld:
        """As a start of the service does, also later: the connector is made again and signs in with what is stored."""
        self.connector = self._connector()
        assert await self.connector.init()
        return self

    # --- the sign-in ---------------------------------------------------------------------------------------------

    @property
    def token(self) -> str:
        """The session stored now."""
        return self.config.values[CONFIG]["credentials"]["access_token"]

    def sign_in(self, account: str, org: str = ORG) -> None:
        """Store a new session, as the planned renewal, another process or an admin's sign-in does."""
        self.config.values[CONFIG]["credentials"] = {
            "access_token": self.org.start_session(account), "refresh_token": "the-refresh-token",
            "id": f"https://login.salesforce.com/id/{org}/{account}",
        }

    async def _renew(self, *_: object) -> None:
        self.renewals += 1
        await asyncio.sleep(0)
        if self.renewal_fails is not None:
            raise self.renewal_fails
        self.sign_in(ADMIN)

    # --- syncs ---------------------------------------------------------------------------------------------------

    async def sync(self) -> None:
        self.org.asked.clear()
        self.connector._notify.reset_mock()
        await self.connector.run_sync()

    async def full_sync(self) -> None:
        """As the platform runs one (sync_runner.py): it clears every checkpoint but those marked to stay, and unlinks what
        the sync neither wrote nor noted as kept, unless the sync says that it did not read everything."""
        points = self.trash.graph.sync_points
        for key in [key for key, point in points.items() if not point.get("keepOnFullSync")]:
            del points[key]
        seen = self.trash.processor.begin_full_sync_run(CONNECTOR_ID)
        try:
            await self.sync()
            if self.connector.full_sync_coverage().complete and not seen.has_gap:
                self._unlink_what_was_missed(seen)
        finally:
            self.trash.processor.end_full_sync_run(CONNECTOR_ID, seen)

    def _unlink_what_was_missed(self, seen: FullSyncSeen) -> None:
        graph = self.trash.graph
        missed = {f"{kind}/{key}" for kind in TRACKED_COLLECTIONS
                  for key in graph.collections.get(kind, {}).keys() - seen.by_collection[kind]}
        for kind in FULL_SYNC_EDGE_COLLECTIONS:
            graph.edges[kind] = [edge for edge in graph.edges.get(kind, []) if not {edge["_from"], edge["_to"]} & missed]

    def notices(self) -> str:
        """What the admins were told of the last sync: a title and a text each. Without that it cannot list posts, which each
        normal sync says of an account without View All Data."""
        told = [call.args[0] for call in self.connector._notify.await_args_list]
        return "\n".join(
            f"{notice.event}: {notice.message}".replace(f"\n- {CHATTER_NEEDS_VIEW_ALL}", "") for notice in told
            if notice.message != f"The sync finished, but:\n- {CHATTER_NEEDS_VIEW_ALL}"
        )

    # --- what is stored ------------------------------------------------------------------------------------------

    def state(self) -> dict[str, tuple[Any, ...]]:
        """Every record by its id at Salesforce: live or not, where it is filed, what it takes its access from, and who
        holds access of their own; every record group (an account, the products) with the last of these. Raises when a
        record is stored twice."""
        stored = self.trash.graph.collections
        records = [row["externalRecordId"] for row in stored["records"].values()]
        groups = [row["externalGroupId"] for row in stored["recordGroups"].values()]
        return {
            **{i: (self.trash.where(i), self.trash.row(i).get("externalGroupId"), frozenset(self.trash.inherits_from(i)),
                   frozenset(self.trash.readers(i))) for i in records},
            **{i: (frozenset(self.trash.group_readers(i)),) for i in groups},
        }

    async def read(self, item: str) -> bytes:
        """The content of a record, as somebody who opens it gets it."""
        record = await self.trash.provider.graph_provider.get_record_by_id(self.trash.row(item)["_key"])
        response = await self.connector.stream_record(record)
        return b"".join([chunk async for chunk in response.body_iterator])

    async def index(self, item: str) -> bytes:
        """As ``read``, asked for by the indexer."""
        with streaming_for_indexing():
            return await self.read(item)


class Renewals(TokenRefreshService):
    """The platform's renewal service in place of the world's stand-in, for a planned renewal that requests run into:
    Salesforce ends the session before as it answers, and the new one is stored only after somebody else asked for it too."""

    def __init__(self, world: HttpWorld, monkeypatch: pytest.MonkeyPatch, *, keeps_refresh_token: bool) -> None:
        super().__init__(world.config, MagicMock(get_document=AsyncMock(return_value={"_key": CONNECTOR_ID})))
        self.world, self.keeps_refresh_token = world, keeps_refresh_token
        self.asked, self.met = 0, False
        self._answered = asyncio.Event()
        self._planned: asyncio.Task[None] | None = None
        endpoint = SimpleNamespace(refresh_access_token=self._answer, close=AsyncMock())
        monkeypatch.setattr(oauth_service, "OAuthProvider", lambda **_: endpoint)
        world.refresh_service = self

    async def begin(self) -> None:
        """The planned renewal, up to where Salesforce has ended the session before."""
        self.world.config.values[CONFIG]["credentials"]["expires_in"] = 600  # seconds: due
        self._planned = asyncio.create_task(self.refresh_connector_token(CONNECTOR_ID, "SALESFORCE"))
        await asyncio.wait_for(self._answered.wait(), 5)

    async def end(self) -> None:
        await self._planned
        await self.stop()

    async def _perform_token_refresh(self, *args: str) -> OAuthToken:
        self.asked += 1
        return await super()._perform_token_refresh(*args)

    async def _build_complete_oauth_config(self, *_: object) -> dict[str, Any]:
        login = "https://login.salesforce.com/services/oauth2"
        return {"clientId": "app", "clientSecret": "secret", "redirectUri": "https://pipeshub.example/callback",
                "authorizeUrl": f"{login}/authorize", "tokenUrl": f"{login}/token", "scopes": []}

    async def _answer(self, refresh_token: str, **_: object) -> OAuthToken:
        self.world.renewals += 1
        session = self.world.org.start_session(ADMIN)
        self._answered.set()
        self.met = await until(lambda: self.asked > 1, timeout=2)
        return OAuthToken(
            session, refresh_token=refresh_token if self.keeps_refresh_token else f"the-one-of-{session}", expires_in=3600,
            id=f"https://login.salesforce.com/id/{ORG}/{ADMIN}",
        )
