"""A file is in PipesHub where Salesforce has it on a record: whoever added it, whenever it was attached, by its name of now.

The deal, case, task, file, deletion and link steps and the entities processor are real, and the access step where a test
asks for it (``with_access``). Salesforce is an in-memory org as an administrator sees it who does not hold the Query All
Files permission, which is how Salesforce sets one up.
"""

from __future__ import annotations

import contextlib
import json
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote, unquote

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    DeleteSource,
    ProgressStatus,
)
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.core.base.data_processor.source_accounts import (
    BUCKETS,
    source_accounts_key,
)
from app.connectors.sources.salesforce import record_files
from app.connectors.sources.salesforce.connector import (
    EMAIL_FILES_SYNC_POINT_KEY,
    FROZEN_USERS_SYNC_POINT_KEY,
)
from app.connectors.sources.salesforce.eligibility import (
    INACTIVE_USERS_SOQL,
    READER_USER_TYPES,
)
from app.connectors.sources.salesforce.sync_notices import (
    FILE_NOT_FOUND,
    FILE_REFUSED,
    FILES_REFUSED,
    FILES_UNCHECKED,
    NO_EMAILS,
    QUERY_ALL_FILES,
)
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.models.entities import AppUser
from app.services.graph_db.common.full_sync_unlink import FULL_SYNC_EDGE_COLLECTIONS
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.trash_store import LIVE, TRASH, TrashStore
from tests.unit.connectors.sources.test_salesforce_files_follow_their_record import (
    ACME,
    CASE,
    FILES,
    GLOBEX,
    _RefusingOrg,
)
from tests.unit.connectors.sources.test_salesforce_files_follow_their_record import (
    _World as _WorldWithCase,
)
from tests.unit.connectors.sources.test_salesforce_private_files import (
    ANA,
    BO,
    CONNECTOR_ID,
    CY,
    OPEN,
    PRIVATE,
    THROUGH_THE_DEAL,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import (
    DEAL,
    EMAIL,
    NOTES,
    PLAN,
    TASK,
    _now,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.models.entities import Record

REPORT, MINUTES = "069000000000006AAA", "069000000000007AAA"      # the files of another person
CASE_TASK, NEW_DEAL = "00T000000000002AAA", "006000000000002AAA"
PARTNER, PAT = "005000000000009AAA", "pat@example.com"      # the one external user of this org
RECORDS, GROUPS, USERS = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value, CollectionNames.USERS.value


def _rows(rows: list[dict[str, Any]], *, done: bool = True) -> SalesforceResponse:
    return SalesforceResponse(success=True, data={"records": rows, "done": done, "totalSize": len(rows)})


def _selected(row: dict[str, Any], names: list[str]) -> dict[str, Any]:
    """Only the fields a query names, as Salesforce answers: ``Id``, or ``What.Type`` of the record it points to."""
    found: dict[str, Any] = {}
    for name in names:
        above, _, field = name.rpartition(".")
        if not above:
            found[name] = row.get(name)
        elif row.get(above) is None:
            found[above] = None
        else:
            found.setdefault(above, {})[field] = row[above].get(field)
    return found


class _OrgOfManyPeople(_RefusingOrg):
    """Asked for a list, it leaves out the files of other people (``theirs``). By its id such a file answers, unless it is one
    of ``closed``. The links of a record name every file on it, and those of a file everything it is on and everybody it was
    shared with. But what the connected user may not see (``unseen``) is in no answer, and there is no error."""

    def __init__(self) -> None:
        super().__init__()
        self.theirs: set[str] = set()
        self.closed: set[str] = set()
        self.unnamed: set[str] = set()      # files whose links do not say which version is the latest
        self.unseen: set[str] = set()
        self.shut: set[tuple[str, str]] = set()      # a user, and a record this user may not open
        self.unsaid: set[str] = set()      # the users of whom it cannot say just now what they may open
        self.names_by_file = True      # whether the links of a file name any for the files of others
        self.denied: set[str] = set()      # what the org lacks, or the connected user's right to it: there is one answer
        self.cut: tuple[str, str] | None = None      # a question about this object by this field gets part of the answer
        self.was_cut = False
        self.log_lags = False      # what was deleted just now is not in the delete log yet
        self.meanwhile: list[tuple[str, Callable[[], None]]] = []      # right after the answer to such a question, once
        self.queries: list[str] = []
        self.calls = 0      # as Salesforce counts them: a composite request is one
        self.fails: set[int] = set()      # the parts of a composite request that are not answered, and what they say instead
        self.instead: dict[str, Any] = {"httpStatusCode": 500, "body": [{"errorCode": "UNKNOWN_EXCEPTION"}]}

    # --- the files -------------------------------------------------------------------------------------------------

    def attach(self, document: str, sobject: str, record: str, *, external: bool = False) -> None:
        """``external``: also for the external users who may see the record. Salesforce makes no new file so by itself once
        an org can have such users."""
        self.add("ContentDocumentLink", f"{document}-{record}", ContentDocumentId=document, LinkedEntityId=record,
                 LinkedEntity={"Type": sobject}, SystemModstamp=_now(),
                 Visibility="AllUsers" if external else "InternalUsers")

    def take_off(self, document: str, record: str) -> None:
        del self.rows["ContentDocumentLink"][f"{document}-{record}"]

    def upload(self, document: str, title: str, *, by: str = ANA, kind: str = "PDF") -> None:
        """As Salesforce holds an uploaded file: its title lacks the extension."""
        self.add("ContentDocument", document, OwnerId=by, SharingPrivacy=OPEN)
        self.add("ContentVersion", f"068{document[3:]}", ContentDocumentId=document, Title=title,
                 PathOnClient=f"{title}.pdf", ContentSize=3, FileExtension="pdf", FileType=kind, Checksum=f"md5-{title}")
        if by != ANA:
            self.theirs.add(document)

    def version(self, document: str) -> dict[str, Any]:
        [version] = [v for v in self.rows["ContentVersion"].values() if v["ContentDocumentId"] == document]
        return version

    def new_version(self, document: str) -> str:
        """Its id. The list of files names it at once, if it names the file."""
        old = self.rows["ContentVersion"].pop(self.version(document)["Id"])
        new = f"{old['Id'][:12]}{int(old['Id'][12:15]) + 100}AAA"
        self.add("ContentVersion", new, **{**old, "Id": new, "Checksum": f"{old['Checksum']}+", "SystemModstamp": _now()})
        return new

    # --- the REST calls -------------------------------------------------------------------------------------------

    def _answer(self, q: str, *, deleted: bool) -> SalesforceResponse:
        assert len(quote(q)) < 16_000, "Salesforce takes no longer address"
        self.queries.append(q)
        answer = self._said(q, re.search(r" FROM (\w+)", q)[1], deleted=deleted)
        for event in [event for event in self.meanwhile if event[0] in q]:
            self.meanwhile.remove(event)
            event[1]()
        return answer

    def _said(self, q: str, sobject: str, *, deleted: bool) -> SalesforceResponse:
        if sobject == "UserRecordAccess":      # nothing about a record the connected user does not see, for nobody
            person, *records = re.findall(r"'(\w+)'", q)
            if person in self.unsaid:
                return SalesforceResponse(success=False, error="HTTP 503", status_code=503, message="[]")
            return _rows([{"RecordId": record, "MaxAccessLevel": "Read"} for record in records
                          if record not in self.unseen and (person, record) not in self.shut])
        if q == INACTIVE_USERS_SOQL:
            return _rows([{"Id": user["Id"]} for user in self.rows["User"].values()
                          if not user["IsActive"] or user["UserType"] not in READER_USER_TYPES])
        if any(f" FROM {what}" in q for what in self.denied):
            said = [{"errorCode": "INVALID_TYPE", "message": f"sObject type '{sobject}' is not supported."}]
            return SalesforceResponse(success=False, error="HTTP 400", status_code=400, message=json.dumps(said))
        answer = self._query(q, deleted=deleted)
        if not answer.success:
            return answer
        by_document = "ContentDocumentId IN" in q
        rows = answer.data["records"]
        if sobject == "ContentDocumentLink":
            assert by_document or "LinkedEntityId IN" in q, "Salesforce answers no question about links without ids"
            archived = {task["Id"] for task in self.rows["Task"].values() if task.get("IsArchived")}
            rows = [row for row in rows if row["LinkedEntityId"] not in self.unseen | archived | self._hidden_emails()]
            if by_document and not self.names_by_file:
                rows = [row for row in rows if row["ContentDocumentId"] not in self.theirs]
            rows = [self._with_its_file(row) for row in rows]
        elif sobject == "ContentVersion":
            hidden = self.closed if by_document else self.theirs | self.closed
            rows = [row for row in rows if row["ContentDocumentId"] not in hidden]
        elif sobject == "ContentDocument":
            rows = [row for row in rows if row["Id"] not in self.theirs]
        elif sobject == "EmailMessage":
            rows = [row for row in rows if row["Id"] not in self._hidden_emails()]
        else:
            rows = [row for row in rows if row["Id"] not in self.unseen and (deleted or not row.get("IsArchived"))]
        rows = [_selected(row, re.match(r"SELECT (.*?) FROM", q)[1].split(", ")) for row in rows]
        cut = self.cut is not None and self.cut[0] == sobject and f"{self.cut[1]} IN" in q and bool(rows)
        self.was_cut |= cut
        return _rows(rows[:-1] if cut else rows, done=not cut)

    def _hidden_emails(self) -> set[str]:
        """An email goes out of sight with its task, and not with the record it is about."""
        return {email["Id"] for email in self.rows["EmailMessage"].values()
                if "EmailMessage" in self.denied or email["ActivityId"] in self.unseen}

    def _with_its_file(self, link: dict[str, Any]) -> dict[str, Any]:
        document = self.rows["ContentDocument"][link["ContentDocumentId"]]
        if "answer" in document:
            return link
        version = self.version(link["ContentDocumentId"])
        return {**link, "ContentDocument": {
            **link["ContentDocument"], "Title": document.get("Title", version["Title"]),
            "FileExtension": version["FileExtension"], "FileType": version["FileType"],
            "LatestPublishedVersionId": None if link["ContentDocumentId"] in self.unnamed else version["Id"],
        }}

    async def soql_query(self, api_version: str, q: str) -> SalesforceResponse:
        self.calls += 1
        return self._answer(q, deleted=False)

    async def soql_query_all(self, api_version: str, q: str) -> SalesforceResponse:
        self.calls += 1
        return self._answer(q, deleted=True)

    async def composite(self, version: str, data: dict[str, Any]) -> SalesforceResponse:
        self.calls += 1
        parts = data["compositeRequest"]
        assert len(parts) <= 5, "Salesforce takes five queries in one request"
        answers = []
        for i, part in enumerate(parts):
            assert part["method"] == "GET"
            answer = self._answer(unquote(part["url"].partition("?q=")[2]), deleted="/queryAll/" in part["url"])
            failed = i in self.fails or not answer.success
            said = self.instead if failed else {"httpStatusCode": 200, "body": answer.data}
            answers.append({"referenceId": part["referenceId"], **said})
        return SalesforceResponse(success=True, data={"compositeResponse": answers})

    async def s_object_get_deleted(self, sobject_api_name: str, version: str, start: str, end: str) -> SalesforceResponse:
        answer = await super().s_object_get_deleted(sobject_api_name, version, start, end)
        if answer.success and self.log_lags:
            answer.data["deletedRecords"] = []
        return answer

    def asked(self, sobject: str, by: str) -> list[str]:
        return [q for q in self.queries if f" FROM {sobject} " in q and f"{by} IN (" in q]


class _World(_WorldWithCase):
    """Ana, whose user the connector signs in with, Bo and Cy are employees with an account here."""

    def __init__(self) -> None:
        super().__init__()
        rows = self.org.rows
        self.org = _OrgOfManyPeople()
        self.org.rows = rows
        self.connector.data_source = self.org
        self.connector._sync_user_list = AsyncMock(side_effect=self._user_step)
        for link in rows["ContentDocumentLink"].values():
            link["Visibility"] = "AllUsers"
        self.known(ana=ANA, bo=BO, cy=CY)
        self.opened: list[tuple[str, set[str]]] = []
        for account in (ACME, GLOBEX):
            self.account(account)

    def account(self, account: str) -> None:
        self.org.add("Account", account)
        self.trash.graph.upsert_node(GROUPS, {
            "_key": f"group-{account}", "externalGroupId": account, "groupType": "SALESFORCE_ORG", "groupName": "An account",
            "connectorId": CONNECTOR_ID, "connectorName": "SALESFORCE", "orgId": self.trash.org_id})

    # --- the people ------------------------------------------------------------------------------------------------

    def known(self, **people: str) -> None:
        for name, user_id in people.items():
            self.user(user_id, "Standard", f"{name}@example.com")
            self.trash.add_user(f"{name}@example.com")

    def user(self, user_id: str, user_type: str, email: str) -> None:
        """A Salesforce user that changed, as the user step stores it."""
        self.org.add("User", user_id, UserType=user_type, Email=email, IsActive=True)
        self.link(user_id, email)

    def link(self, user_id: str, email: str) -> None:
        """A person here, by the address, is linked to one Salesforce user: the one that changed last. Without an account
        here they are not active."""
        if f"user-{email}" not in self.trash.graph.collections.get(USERS, {}):
            self.leaves(email)
        self.trash.graph.upsert_node("appUsers", {
            "_key": email, "userId": user_id, "email": email, "orgId": self.trash.org_id,
            "appName": Connectors.SALESFORCE.value, "connectorId": CONNECTOR_ID})

    async def _user_step(self, api_version: str, _run_started_ms: int) -> None:
        """It links nobody: ``user`` does. What it notes for the steps after it is real."""
        frozen = await self.connector._eligibility(api_version).frozen_user_ids()
        if frozen is not None:
            await self.connector.user_sync_point.update_sync_point(
                FROZEN_USERS_SYNC_POINT_KEY, {"userIds": sorted(frozen), "keepOnFullSync": True})

    def cannot_sign_in(self, user_id: str, how: str = "switched off") -> None:
        if how == "frozen":
            self.org.add("UserLogin", f"0Yw{user_id[3:]}", UserId=user_id, IsFrozen=True)
        else:
            self.org.rows["User"][user_id].update(IsActive=False, LastModifiedDate=_now())

    def leaves(self, email: str = PAT, *, switched_off: bool = False) -> None:
        """The account here is removed, or an admin switches it off."""
        self.trash.add_user(email)
        self.trash.graph.collections[USERS][f"user-{email}"].update({"isDisabled": True} if switched_off else {"isActive": False})

    def joins(self, email: str = PAT) -> None:
        self.trash.add_user(email)

    def partner(self, user_type: str = "PowerPartner", *, joined: bool = True) -> None:
        """Pat is an external user, and opens every record in Salesforce."""
        self.user(PARTNER, user_type, PAT)
        if joined:
            self.joins()

    def with_access(self) -> None:
        """From here on the access step runs too."""
        vars(self.connector).pop("_sync_permissions_edges")

    def opens(self, item: str) -> set[str]:
        """Who opens it, by a grant of their own or through what it takes its access from."""
        if self.trash.where(item) != LIVE:
            return set()
        found = self.trash.readers(item)
        for above in self.trash.inherits_from(item):
            found |= self.opens(above) if self.trash.row(above) else self.trash.group_readers(above)
        return found

    def watch(self, document: str) -> None:
        """From here on ``opened`` has who opens each copy of this file, after every edge that is stored."""
        add = self.trash.graph.add_edge

        def adds(collection: str, edge: dict[str, Any]) -> dict[str, Any]:
            stored = add(collection, edge)
            self.opened += [(item, self.opens(item)) for item in self.copies(document)]
            return stored

        self.trash.graph.add_edge = adds

    # --- the records and files -------------------------------------------------------------------------------------

    def add_deal(self) -> None:
        self.org.add("Opportunity", NEW_DEAL, Name="New deal", StageName="Open", LastModifiedDate=_now(), SystemModstamp=_now())

    def somebody_adds(self, document: str, sobject: str, record: str, title: str = "report", *, external: bool = False) -> str:
        """A file of another person, on the record. Answers what its copy there is stored as."""
        self.org.upload(document, title, by=BO)
        self.org.attach(document, sobject, record, external=external)
        return f"{document}-{record}"

    def rename(self, document: str, title: str) -> None:
        """Salesforce changes the title of the document, and no date."""
        self.org.rows["ContentDocument"][document]["Title"] = title

    def only_changed_since_2025(self) -> None:
        start = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        self.config["filters"] = {"sync": {"values": {
            "modified": {"operator": "is_after", "type": "datetime", "value": {"start": start, "end": None}},
        }}}

    async def full_sync(self) -> None:
        """With what the platform does before one, and once it ends: a record it neither wrote nor was told to keep stays
        stored, without its links."""
        self.trash.written.clear()
        points = self.trash.graph.sync_points
        self.trash.graph.sync_points = {key: point for key, point in points.items() if point.get("keepOnFullSync")}
        kept: set[str] = set()
        self.trash.processor.note_kept_records = lambda _connector_id, record_ids: kept.update(record_ids)
        await self.sync()
        missed = {f"{RECORDS}/{key}" for key, row in self.trash.graph.collections[RECORDS].items()
                  if row["externalRecordId"] not in self.trash.written and not row.get("isDeleted") and key not in kept}
        edges = self.trash.graph.edges
        for collection in FULL_SYNC_EDGE_COLLECTIONS:
            edges[collection] = [e for e in edges.get(collection, []) if not missed & {e["_from"], e["_to"]}]

    async def stops_once(self, monkeypatch: pytest.MonkeyPatch, so_far: Callable[[], bool]) -> None:
        """A sync that stops at the first thing it notes once that is so."""
        write = TrashStore.update_sync_point

        async def update_sync_point(store: TrashStore, *args: object, **kwargs: object) -> None:
            if so_far():
                raise RuntimeError("the store went away")
            await write(store, *args, **kwargs)

        with monkeypatch.context() as m, pytest.raises(RuntimeError, match="the store went away"):
            m.setattr(TrashStore, "update_sync_point", update_sync_point)
            await self.connector.run_sync()
        assert so_far()

    async def cut_sync(self, sobject: str, field: str) -> None:
        """Salesforce gives part of an answer about this object, and no way to the rest."""
        self.org.cut = (sobject, field)
        with contextlib.suppress(IncompleteSyncError):
            await self.connector.run_sync()
        self.org.cut = None
        assert self.org.was_cut
        assert not self.connector.full_sync_coverage().complete

    def there(self, *items: str) -> list[bool]:
        """Whether each is live and filed in a record group: nobody finds a record that is in none."""
        return [self.trash.where(item) == LIVE and bool(self.trash.graph.get_edges_from_node(
            f"{RECORDS}/{self.trash.row(item)['_key']}", CollectionNames.BELONGS_TO.value)) for item in items]

    def access(self, item: str | None = None) -> tuple[set[str], set[str]] | None:
        item = item or self.item
        return super().access(item) if self.trash.row(item) else None

    def copies(self, document: str) -> set[str]:
        return {row["externalRecordId"] for row in self.trash.graph.collections.get(RECORDS, {}).values()
                if row["externalRecordId"].startswith(document)}

    def sent_for_indexing(self) -> set[str]:
        rows = self.trash.graph.collections[RECORDS]
        return {rows[key]["externalRecordId"] for key, _ in self.trash.events}

    def notices(self) -> list[dict[str, Any]]:
        """What reaches people, through the platform's own way of holding back a notice they already got."""
        sent: list[dict[str, Any]] = []

        async def publish_notification(**notice: object) -> bool:
            sent.append(notice)
            return True

        del self.connector._notify
        self.connector._notification_cache = {}      # one for all connectors otherwise
        self.connector.created_by = "the admin"
        self.connector._notification_service = SimpleNamespace(publish_notification=publish_notification)
        return sent


async def _linked_people(store: TrashStore, org_id: str, connector_id: str, *, raise_on_error: bool = False) -> list[AppUser]:
    """As the stores answer: each link with the person it is of."""
    people = {row["email"]: row for row in store._s.collections[USERS].values()}
    return [AppUser.from_arango_user({**people[link["email"]], "sourceUserId": link["userId"], "appName": link["appName"],
                                      "connectorId": connector_id})
            for link in store._s.collections.get("appUsers", {}).values()]


async def _edges_of(
    store: TrashStore, node_id: str, collection: str, *, raise_on_error: bool = False,
) -> list[dict[str, Any]]:
    return store._s.get_edges_from_node(node_id, collection)


def staged(monkeypatch: pytest.MonkeyPatch) -> _World:
    monkeypatch.setattr(record_files, "_STORED_AT_ONCE", 2)      # no test has thousands of records
    monkeypatch.setattr(TrashStore, "get_app_users", _linked_people)
    monkeypatch.setattr(TrashStore, "get_edges_from_node_with_target_name", _edges_of, raising=False)
    return _World()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return staged(monkeypatch)


def _by_id(org: _OrgOfManyPeople) -> list[str]:
    return org.asked("ContentVersion", "ContentDocumentId")


ON = [("Opportunity", DEAL, DEAL), ("Case", CASE, CASE), ("Task", TASK, TASK), ("EmailMessage", EMAIL, TASK),
      ("Account", ACME, ACME)]


class TestWhoeverAddedIt:
    @pytest.mark.parametrize("first", [True, False], ids=["first sync", "later sync"])
    @pytest.mark.parametrize(("sobject", "record", "filed_under"), ON, ids=["deal", "case", "task", "email", "account"])
    async def test_it_is_read_through_its_record(
        self, world: _World, sobject: str, record: str, filed_under: str, *, first: bool,
    ) -> None:
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        if not first:
            await world.sync()
            world.trash.settle()
        world.somebody_adds(REPORT, sobject, record)

        await world.sync()

        item = f"{REPORT}-{filed_under}"
        assert world.access(item) == ({filed_under}, set())
        assert world.trash.row(item)["recordName"] == "report.pdf"
        assert world.trash.indexed_again(item)
        assert world.copies(REPORT) == {item}

    async def test_one_on_an_email_and_on_the_email_s_task_is_read_once(self, world: _World) -> None:
        """Both make one copy, under the task."""
        await world.sync()
        world.trash.settle()
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        item = world.somebody_adds(REPORT, "Task", TASK)
        world.org.attach(REPORT, "EmailMessage", EMAIL)

        await world.sync()

        assert world.copies(REPORT) == {item}
        assert len(world.trash.events) == 1

    @pytest.mark.parametrize("by_file", [True, False], ids=["by its file too", "by its record only"])
    async def test_it_comes_with_a_new_record(self, world: _World, *, by_file: bool) -> None:
        world.org.names_by_file = by_file
        await world.sync()
        world.trash.settle()
        world.add_deal()
        item = world.somebody_adds(REPORT, "Opportunity", NEW_DEAL)

        await world.sync()

        assert world.access(item) == ({NEW_DEAL}, set())
        assert world.copies(REPORT) == {item}
        assert world.sent_for_indexing() == {NEW_DEAL, item}

    async def test_it_stays_through_the_syncs_after(self, world: _World) -> None:
        """The list of files, which says what is deleted in Salesforce, does not name it."""
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.trash.settle()

        for sync in (world.sync, world.full_sync, world.sync):
            await sync()
            assert world.there(item, world.item) == [True] * 2
            assert world.access(item) == THROUGH_THE_DEAL
        assert not {item, world.item} & world.sent_for_indexing()

    async def test_a_new_version_of_it_is_read(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.trash.settle()

        new = world.org.new_version(REPORT)
        await world.sync()

        assert world.trash.row(item)["externalRevisionId"] == new
        assert world.sent_for_indexing() == {item}


class TestContentSalesforceDoesNotGive:
    async def test_it_is_listed_with_the_reason_and_the_admin_is_told_once(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.closed.add(REPORT)
        sent = world.notices()

        await world.sync()
        assert len(sent) == 1
        row = world.trash.snapshot(item)
        for _ in range(2):
            world.trash.written.clear()
            await world.sync()
            assert world.trash.row(item) == row
            assert item not in world.trash.written

        assert (row["recordName"], row["indexingStatus"], row["reason"]) == (
            "report.pdf", ProgressStatus.FAILED.value, FILE_REFUSED)
        assert world.access(item) == THROUGH_THE_DEAL
        assert item not in world.sent_for_indexing()
        [notice] = sent
        assert QUERY_ALL_FILES in notice["message"]
        assert "View All Data" in notice["message"], "Salesforce gives the one only with the other"

    @pytest.mark.parametrize("unnamed", [set(), {REPORT}], ids=["its link names the version", "its link does not"])
    async def test_it_is_read_once_salesforce_gives_it(self, world: _World, unnamed: set[str]) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.closed.add(REPORT)
        world.org.unnamed = unnamed
        await world.sync()
        assert world.trash.row(item)["indexingStatus"] == ProgressStatus.FAILED.value
        world.trash.events.clear()

        world.org.closed.clear()
        await world.sync()

        row = world.trash.row(item)
        assert row["externalRevisionId"] == world.org.version(REPORT)["Id"]
        assert row.get("reason") is None
        assert world.trash.indexed_again(item)

    async def test_one_read_before_keeps_its_text(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.trash.settle()
        before = world.trash.snapshot(item)

        world.org.closed.add(REPORT)
        world.rename(REPORT, "summary")
        await world.sync()

        row = world.trash.row(item)
        assert row["recordName"] == "summary.pdf"
        kept = ("indexingStatus", "externalRevisionId", "md5Checksum", "mimeType", "sizeInBytes")
        assert {name: row.get(name) for name in kept} == {name: before.get(name) for name in kept}
        assert world.trash.events == []

    async def test_the_reason_is_there_with_manual_indexing_too(self, world: _World) -> None:
        world.config["filters"] = {"indexing": {"values": {
            "enable_manual_sync": {"operator": "is", "type": "boolean", "value": True},
        }}}
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.closed.add(REPORT)

        await world.sync()

        assert world.trash.row(world.item)["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        row = world.trash.row(item)
        assert (row["indexingStatus"], row["reason"]) == (ProgressStatus.FAILED.value, FILE_REFUSED)

    async def test_a_refused_download_is_told_by_the_next_sync(self, world: _World) -> None:
        """Salesforce shows the version and refuses what is in it: indexing has put the reason on the record."""
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.trash.settle()
        sent = world.notices()
        world.trash.row(item).update(indexingStatus=ProgressStatus.FAILED.value, reason=FILE_REFUSED)

        await world.sync()

        assert [FILES_REFUSED in notice["message"] for notice in sent] == [True]
        assert item not in world.trash.written

    async def test_an_answer_that_stops_half_way_is_no_refusal(self, world: _World) -> None:
        items = world.somebody_adds(REPORT, "Opportunity", DEAL), world.somebody_adds(MINUTES, "Case", CASE, "minutes")
        sent = world.notices()

        await world.cut_sync("ContentVersion", "ContentDocumentId")

        assert sorted(world.where(*items), key=str) == [None, LIVE]
        assert [notice for notice in sent if FILES_REFUSED in notice["message"]] == []

        await world.sync()
        assert all(world.trash.indexed_again(item) for item in items)

    async def test_nobody_is_told_while_every_file_can_be_read(self, world: _World) -> None:
        world.somebody_adds(REPORT, "Opportunity", DEAL)
        sent = world.notices()

        await world.sync()
        await world.sync()

        assert sent == []

    @pytest.mark.parametrize(("status", "answer", "reason"), [
        (403, '[{"errorCode":"INSUFFICIENT_ACCESS_OR_READONLY","message":"insufficient access rights"}]', FILE_REFUSED),
        (404, '[{"errorCode":"NOT_FOUND","message":"The requested resource does not exist"}]', FILE_NOT_FOUND),
        (403, '[{"errorCode":"REQUEST_LIMIT_EXCEEDED","message":"TotalRequests Limit exceeded."}]', None),
        (500, "", None),
    ], ids=["refused", "not found", "allowance used up", "outage"])
    async def test_a_download_says_why_it_failed(
        self, world: _World, status: int, answer: str, reason: str | None,
    ) -> None:
        await world.sync()
        record = await world.trash.processor.get_record_by_external_id(CONNECTOR_ID, world.item)
        response = MagicMock(status_code=status, headers={}, aread=AsyncMock(return_value=answer.encode()))
        request = MagicMock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=None))
        world.connector._get_access_token = AsyncMock(return_value="token")
        world.connector._http_client = MagicMock(stream=MagicMock(return_value=request))

        with pytest.raises(HTTPException) as raised:
            [chunk async for chunk in world.connector._stream_salesforce_file_content(record)]

        assert (raised.value.detail == reason) is (reason is not None)
        assert raised.value.detail not in {FILE_REFUSED, FILE_NOT_FOUND} - {reason}

    async def test_a_reindex_of_one_without_a_version_says_why(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.closed.add(REPORT)
        await world.sync()
        record = await world.trash.processor.get_record_by_external_id(CONNECTOR_ID, item)

        with pytest.raises(HTTPException) as raised:
            [chunk async for chunk in world.connector._stream_salesforce_file_content(record)]

        assert (raised.value.status_code, raised.value.detail) == (403, FILE_REFUSED)


class TestWheneverItWasAttached:
    @pytest.mark.parametrize("whose", ["the admin's", "somebody else's"])
    async def test_an_old_file_appears_at_one_more_record(self, world: _World, whose: str) -> None:
        document = PLAN if whose == "the admin's" else REPORT
        if document == REPORT:
            world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.trash.settle()
        processor = world.trash.processor
        processor.get_record_by_external_id = AsyncMock(wraps=processor.get_record_by_external_id)

        world.org.attach(document, "Case", CASE)
        await world.sync()

        looked_up = {call.args[1] for call in processor.get_record_by_external_id.await_args_list}
        assert {item for item in looked_up if item.startswith(document)} == {f"{document}-{CASE}"}, "and not at the other one"
        assert world.access(f"{document}-{CASE}") == ({CASE}, set())
        assert world.access(f"{document}-{DEAL}") == THROUGH_THE_DEAL
        assert world.sent_for_indexing() == {f"{document}-{CASE}"}
        assert set(world.trash.written) == {f"{document}-{CASE}"}

    async def test_one_uploaded_first_appears_when_it_is_attached(self, world: _World) -> None:
        world.org.upload(REPORT, "report")
        await world.sync()
        assert f"{REPORT}-{DEAL}" not in world.copies(REPORT)

        world.org.attach(REPORT, "Opportunity", DEAL)
        await world.sync()

        assert world.access(f"{REPORT}-{DEAL}") == THROUGH_THE_DEAL

    async def test_one_on_an_account_that_an_earlier_version_filed_where_nobody_reads_it(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Account", ACME)
        await world.sync()
        world.trash.settle()
        record = await world.trash.processor.get_typed_record_by_external_id(CONNECTOR_ID, item)
        record.external_record_group_id = world.files_group
        await world.trash.processor.on_record_metadata_update(record)
        assert world.placed(item) == (world.files_group, {world.files_group})

        await world.sync()

        assert world.placed(item) == (ACME, {ACME})
        assert world.trash.events == []

    @pytest.mark.parametrize("kind", ["SNOTE", "LINK"], ids=["note", "web link"])
    async def test_a_note_or_a_web_link_is_no_file(self, world: _World, kind: str) -> None:
        """Salesforce keeps them among its files. The admin's own come with the list of files, as ever, and are followed."""
        for document, by in ((REPORT, BO), (MINUTES, ANA)):
            world.org.upload(document, "remarks", by=by, kind=kind)
            world.org.attach(document, "Opportunity", DEAL)

        for sync in (world.sync, world.sync, world.full_sync, world.sync):
            await sync()
            assert world.copies(REPORT) == set()
            assert world.there(f"{MINUTES}-{DEAL}") == [True]
        assert _by_id(world.org) == []

        world.rename(MINUTES, "Remarks of 2027")
        await world.sync()
        assert world.trash.row(f"{MINUTES}-{DEAL}")["recordName"] == "Remarks of 2027.pdf"

    async def test_what_a_person_deleted_in_pipeshub_stays_deleted(self, world: _World) -> None:
        await world.sync()
        world.trash.settle()
        world.trash.row(world.item).update(
            isDeleted=True, deletedAtTimestamp=1, deleteSource=DeleteSource.USER.value, deleteBatchId="batch-1")
        world.org.queries.clear()

        await world.sync()

        assert world.where(world.item, world.task_file) == [TRASH, LIVE]
        assert world.trash.events == []
        assert _by_id(world.org) == [], "nor is it read again"


class TestMergedAccounts:
    @pytest.mark.parametrize("by", [ANA, BO], ids=["the admin's", "somebody else's"])
    async def test_a_file_of_the_loser_is_under_the_winner(self, world: _World, by: str) -> None:
        """A merge moves the links and what hangs under the account. The files themselves do not change."""
        world.put_under(GLOBEX, "Opportunity", DEAL)
        world.org.upload(REPORT, "report", by=by)
        world.org.attach(REPORT, "Account", GLOBEX)
        await world.sync()
        assert world.access(f"{REPORT}-{GLOBEX}") == ({GLOBEX}, set())

        world.org.take_off(REPORT, GLOBEX)
        world.org.attach(REPORT, "Account", ACME)
        world.org.rows["Account"][GLOBEX].update(IsDeleted=True, MasterRecordId=ACME, SystemModstamp=_now())
        world.put_under(ACME, "Opportunity", DEAL)
        await world.sync()

        assert world.access(f"{REPORT}-{ACME}") == ({ACME}, set())
        assert LIVE not in world.where(f"{REPORT}-{GLOBEX}")
        assert world.placed(world.item) == (ACME, {DEAL}), "the deal took its own file along"


class TestBackInTheFilter:
    @pytest.mark.parametrize("account", [ACME, GLOBEX], ids=["in place", "under another account"])
    @pytest.mark.parametrize(("by", "by_file"), [(ANA, True), (BO, True), (BO, False)],
                             ids=["the admin's files", "somebody else's files", "files named by their records only"])
    @pytest.mark.parametrize(("sobject", "record", "task", "on_task"), [
        ("Opportunity", DEAL, TASK, ("Task", TASK)), ("Case", CASE, CASE_TASK, ("EmailMessage", EMAIL)),
    ], ids=["deal", "case"])
    async def test_an_edited_record_brings_its_tasks_and_files(
        self, world: _World, sobject: str, record: str, task: str, on_task: tuple[str, str], by: str, account: str,
        *, by_file: bool,
    ) -> None:
        world.org.names_by_file = by_file
        for row in (world.org.rows["Opportunity"][DEAL], world.org.rows["Case"][CASE]):
            row.update(AccountId=ACME, Account={"Name": "An account"})
        world.org.add("Task", CASE_TASK, Subject="Check", Status="Open", WhatId=CASE, What={"Type": "Case"})
        world.org.add("EmailMessage", EMAIL, ActivityId=CASE_TASK)
        for document, title, kind, on in ((REPORT, "report", sobject, record), (MINUTES, "minutes", *on_task)):
            world.org.upload(document, title, by=by)
            world.org.attach(document, kind, on)
        belongings, other = (f"{REPORT}-{record}", task, f"{MINUTES}-{task}"), CASE if record == DEAL else DEAL
        await world.sync()
        assert world.there(record, *belongings, other) == [True] * 5
        world.only_changed_since_2025()
        await world.full_sync()
        await world.sync()
        assert world.there(record, *belongings, other) == [False] * 5
        world.trash.settle()

        world.change(sobject, record, Name="Bigger deal", Subject="Login fails", AccountId=account)
        for _ in range(2):
            await world.sync()

            assert world.there(record, *belongings) == [True] * 4
            assert world.placed(belongings[0]) == (account, {record})
            assert world.placed(belongings[2]) == (account, {task})
            assert world.there(other) == [False], "the filter still leaves it out"
            assert record in world.sent_for_indexing()
            assert not {belongings[0], belongings[2]} & world.sent_for_indexing(), "read before, and not changed"

    async def test_a_file_taken_off_meanwhile_stays_away(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.only_changed_since_2025()
        await world.full_sync()

        world.org.take_off(REPORT, DEAL)
        world.change("Opportunity", DEAL, Name="Bigger deal")
        await world.sync()

        assert world.there(DEAL, world.item, item) == [True, True, False]

    async def test_a_deal_that_did_not_change_comes_back_too(self, world: _World) -> None:
        """The connected user could not see it while a full sync ran. Since then only Salesforce's own stamp has moved."""
        everything = (DEAL, TASK, world.item, world.task_file)
        await world.sync()
        deal = world.org.rows["Opportunity"].pop(DEAL)
        await world.full_sync()
        assert world.there(*everything) == [False] * 4
        world.trash.settle()

        world.org.rows["Opportunity"][DEAL] = {**deal, "SystemModstamp": _now()}
        await world.sync()

        assert world.there(*everything) == [True] * 4
        assert not {TASK, world.item, world.task_file} & world.sent_for_indexing()

    async def test_a_case_that_did_not_change_comes_back_too(self, world: _World) -> None:
        """The filter was taken away, and the full sync after that could not read the cases."""
        await world.sync()
        world.only_changed_since_2025()
        await world.full_sync()
        assert world.there(CASE, world.case_file) == [False] * 2

        world.config.clear()
        world.trash.graph.sync_points.clear()
        await world.sync_without("Case")
        world.trash.settle()
        await world.sync()

        assert world.there(CASE, world.case_file) == [True] * 2
        assert world.sent_for_indexing() == set()


class TestItsNameOfNow:
    @pytest.mark.parametrize("stamped", [False, True], ids=["no date moves", "its version is stamped"])
    @pytest.mark.parametrize("document", [PLAN, REPORT], ids=["the admin's", "somebody else's"])
    async def test_a_renamed_file(self, world: _World, document: str, *, stamped: bool) -> None:
        world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.trash.settle()
        world.trash.processor._publish_record_titles.reset_mock()

        world.rename(document, "Offer 2027")
        if stamped:
            world.org.version(document)["SystemModstamp"] = _now()
        await world.sync()

        item = f"{document}-{DEAL}"
        assert world.trash.row(item)["recordName"] == "Offer 2027.pdf"
        published = world.trash.processor._publish_record_titles.await_args_list
        assert [r.record_name for call in published for r in call.args[0]] == ["Offer 2027.pdf"], "search finds it by that"
        assert world.access(item) == THROUGH_THE_DEAL
        assert world.trash.events == [], "its text is what it was"
        assert set(world.trash.written) == {item}

    async def test_a_title_that_has_the_extension_gets_no_second_one(self, world: _World) -> None:
        world.org.upload(REPORT, "Plan.PDF")
        world.org.attach(REPORT, "Opportunity", DEAL)
        await world.sync()

        assert world.trash.row(f"{REPORT}-{DEAL}")["recordName"] == "Plan.PDF"


class TestTakenAway:
    @pytest.mark.parametrize("document", [PLAN, REPORT], ids=["the admin's", "somebody else's"])
    async def test_off_one_of_two_records_and_then_deleted(self, world: _World, document: str) -> None:
        world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.attach(document, "Case", CASE)
        on_deal, on_case = f"{document}-{DEAL}", f"{document}-{CASE}"
        await world.sync()
        assert world.where(on_deal, on_case) == [LIVE] * 2

        world.org.take_off(document, DEAL)
        await world.sync()
        assert world.where(on_deal, on_case) == [TRASH, LIVE]
        assert world.access(on_case) == ({CASE}, set())

        world.delete(document)
        await world.sync()
        assert world.where(on_deal, on_case) == [TRASH] * 2
        assert world.where(world.task_file, world.case_file) == [LIVE] * 2

    async def test_off_a_task_that_is_about_nothing_pipeshub_holds(self, world: _World) -> None:
        world.change("Task", TASK, WhatId=None, What=None)
        await world.sync()
        assert world.access(world.task_file) == ({TASK}, set())

        world.org.take_off(NOTES, TASK)
        await world.sync()

        assert world.where(world.task_file, world.item) == [TRASH, LIVE]

    @pytest.mark.parametrize("emails", ["shown", "not any more"])
    async def test_off_a_record_that_moves_before_a_full_sync(self, world: _World, emails: str) -> None:
        """The deal takes along what is stored, and to the full sync that is written. What may be on an email stays."""
        world.org.names_by_file = False
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        world.somebody_adds(REPORT, "EmailMessage", EMAIL)
        gone, on_email = world.somebody_adds(MINUTES, "Opportunity", DEAL), f"{REPORT}-{TASK}"
        await world.sync()
        if emails == "not any more":
            world.org.denied = {"EmailMessage"}

        world.org.take_off(MINUTES, DEAL)
        world.put_under(GLOBEX, "Opportunity", DEAL)
        for sync in (world.full_sync, world.sync):
            await sync()
            assert world.there(DEAL, world.item, TASK, on_email, gone) == [True] * 4 + [False]

    async def test_one_on_no_record_goes_when_it_is_deleted(self, world: _World) -> None:
        world.org.upload(REPORT, "report")
        await world.sync()
        assert world.where(REPORT) == [LIVE]

        world.delete(REPORT)
        await world.sync()

        assert world.where(REPORT, world.item) == [TRASH, LIVE]

    async def test_a_failed_question_takes_nothing_away(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()

        await world.sync_without("ContentDocumentLink")

        assert world.where(item, world.item) == [LIVE] * 2


def _told(sent: list[dict[str, Any]], what: str) -> int:
    return sum(what in notice["message"] for notice in sent)


class TestOutOfSight:
    """Asked about a record the connected user may not see, Salesforce gives no row and no error. So a file that is not named
    any more need not be gone."""

    @pytest.mark.parametrize("by_file", [True, False], ids=["by its file too", "by its records only"])
    @pytest.mark.parametrize(("sobject", "record", "filed_under"), ON, ids=["deal", "case", "task", "email", "account"])
    async def test_a_record_the_connected_user_does_not_see_any_more_keeps_its_files(
        self, world: _World, sobject: str, record: str, filed_under: str, *, by_file: bool,
    ) -> None:
        world.org.names_by_file = by_file
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        for document, by in ((REPORT, BO), (MINUTES, ANA)):
            world.org.upload(document, "report", by=by)
            world.org.attach(document, sobject, record)
        files = f"{REPORT}-{filed_under}", f"{MINUTES}-{filed_under}"
        await world.sync()
        world.trash.settle()
        sent = world.notices()

        world.org.unseen = {filed_under}
        for _ in range(2):
            await world.sync()
            assert world.where(*files) == [LIVE] * 2
            assert [world.access(item) for item in files] == [({filed_under}, set())] * 2
        assert (_told(sent, FILES_UNCHECKED), _told(sent, NO_EMAILS)) == (1, 0)

        world.org.take_off(REPORT, record)
        await world.sync()
        assert world.where(*files) == [LIVE] * 2, "nobody can tell"
        assert _told(sent, FILES_UNCHECKED) == 1

        world.org.unseen = set()
        await world.sync()
        assert world.where(*files) == [TRASH, LIVE]
        assert not set(files) & world.sent_for_indexing()

    @pytest.mark.parametrize("by_file", [True, False], ids=["by its file too", "by its records only"])
    async def test_a_private_file_there_stays_private(self, world: _World, *, by_file: bool) -> None:
        world.org.names_by_file = by_file
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.attach(REPORT, "Case", CASE)
        world.mark(PRIVATE, REPORT)
        await world.sync()

        world.org.unseen = {DEAL}
        for _ in range(2):
            await world.sync()
            assert world.access(item) == world.access(f"{REPORT}-{CASE}") == (set(), {"bo@example.com"})

    @pytest.mark.parametrize("first", ["sync", "full_sync"])
    async def test_the_emails_it_may_not_read_any_more(self, world: _World, first: str) -> None:
        """Then Salesforce says that it knows no emails, as it says in an org that has none."""
        world.org.names_by_file = False
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        world.somebody_adds(REPORT, "EmailMessage", EMAIL)
        on_email, on_task = f"{REPORT}-{TASK}", world.somebody_adds(MINUTES, "Task", TASK)
        on_deal = f"{MINUTES}-{DEAL}"
        world.org.attach(MINUTES, "Opportunity", DEAL)
        await world.sync()
        world.trash.settle()
        sent = world.notices()

        world.org.denied = {"EmailMessage"}
        for record in (TASK, DEAL):
            world.org.take_off(MINUTES, record)
        for sync in (getattr(world, first), world.sync, world.full_sync, world.sync):
            await sync()
            assert world.there(on_email, world.task_file) == [True] * 2
            assert world.access(on_email) == ({TASK}, set())
            assert world.there(on_task) == [True], "it may be on an email of this task"
            assert world.there(on_deal) == [False], "a deal has no emails of its own"
            assert _told(sent, FILES_UNCHECKED) == 1

        world.org.denied = set()
        await world.sync()
        assert world.there(on_email, on_task, world.task_file) == [True, False, True]
        assert on_email not in world.sent_for_indexing()

    async def test_one_on_such_an_email_that_is_taken_off_the_task(self, world: _World) -> None:
        """Salesforce could say until now which emails there are: it is still on one."""
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        item = world.somebody_adds(REPORT, "Task", TASK)
        world.org.attach(REPORT, "EmailMessage", EMAIL)
        await world.sync()
        world.org.denied = {"EmailMessage"}
        await world.sync()

        world.org.take_off(REPORT, TASK)
        for _ in range(2):
            await world.sync()
            assert world.there(item) == [True]

    async def test_one_on_such_an_email_goes_out_of_the_filter_with_its_task(self, world: _World) -> None:
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        world.somebody_adds(REPORT, "EmailMessage", EMAIL)
        await world.sync()

        world.org.denied = {"EmailMessage"}
        world.only_changed_since_2025()
        for sync in (world.full_sync, world.sync):
            await sync()
            assert world.there(TASK, f"{REPORT}-{TASK}") == [False] * 2

    @pytest.mark.parametrize("gone", ["off the email", "off the task itself", "the file", "the email"])
    @pytest.mark.parametrize(("sobject", "record"), [("Opportunity", DEAL), ("Case", CASE), ("Account", ACME)],
                             ids=["deal", "case", "account"])
    async def test_a_task_about_such_a_record_is_in_sight(
        self, world: _World, sobject: str, record: str, gone: str,
    ) -> None:
        """And so are its emails: Salesforce hides them with their task, and not with the record it is about."""
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        world.change("Task", TASK, WhatId=record, What={"Type": sobject})
        on = TASK if gone == "off the task itself" else EMAIL
        world.somebody_adds(REPORT, "Task" if on == TASK else "EmailMessage", on)
        item = f"{REPORT}-{TASK}"
        await world.sync()
        sent = world.notices()

        world.org.unseen = {record}
        await world.sync()
        assert world.access(item) == ({TASK}, set())

        if gone == "the file":
            world.delete(REPORT)
        else:
            world.org.take_off(REPORT, on)
        if gone == "the email":
            del world.org.rows["EmailMessage"][EMAIL]
        await world.sync()
        assert world.where(item, world.task_file) == [TRASH, LIVE]
        assert _told(sent, FILES_UNCHECKED) == (0 if record == ACME else 1), "of the files on the record itself"

    async def test_an_org_without_emails_keeps_nothing_for_their_sake(self, world: _World) -> None:
        world.org.denied = {"EmailMessage"}
        item = world.somebody_adds(REPORT, "Task", TASK)
        await world.sync()
        sent = world.notices()

        world.org.take_off(REPORT, TASK)
        await world.sync()
        assert world.where(item, world.task_file) == [TRASH, LIVE]

        world.delete(NOTES)
        await world.sync()
        assert world.where(world.task_file) == [TRASH]
        assert sent == []

    @staticmethod
    async def stored_by_an_earlier_version(world: _World) -> tuple[str, str]:
        """It did not note whether Salesforce ever showed an email, and now it shows none. Answers a copy on a task that came
        by an email, and one whose file is on the task itself."""
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        world.somebody_adds(REPORT, "EmailMessage", EMAIL)
        on_task = world.somebody_adds(MINUTES, "Task", TASK)
        await world.sync()
        for key in [key for key in world.trash.graph.sync_points if key.endswith("/email_files")]:
            del world.trash.graph.sync_points[key]
        world.org.denied = {"EmailMessage"}
        world.org.names_by_file = False
        return f"{REPORT}-{TASK}", on_task

    @pytest.mark.parametrize("first", ["sync", "full_sync"])
    async def test_while_emails_were_never_shown_it_may_be_gone_or_on_one(self, world: _World, first: str) -> None:
        """An org without emails answers the same. So the admins are told, and the next full sync takes it out."""
        on_email, on_task = await self.stored_by_an_earlier_version(world)
        sent = world.notices()

        for sync in (getattr(world, first), world.sync):
            await sync()
            assert world.there(on_email, on_task, world.task_file) == [True] * 3
            assert world.access(on_email) == ({TASK}, set())
        assert (_told(sent, NO_EMAILS), _told(sent, FILES_UNCHECKED)) == (1, 0)

        world.org.unseen = {TASK}
        await world.sync()
        world.org.unseen = set()
        world.org.take_off(MINUTES, TASK)
        await world.sync()
        assert world.there(on_email, on_task) == [True, False], "what goes missing later was on no email"

        sent.clear()
        world.connector._notification_cache.clear()
        for sync in (world.full_sync, world.sync, world.full_sync):
            await sync()
            assert world.there(on_email, world.task_file) == [False, True]
        assert sent == []
        points = world.connector.records_sync_point
        points.update_sync_point = AsyncMock(wraps=points.update_sync_point)
        await world.sync()
        assert EMAIL_FILES_SYNC_POINT_KEY not in [call.args[0] for call in points.update_sync_point.await_args_list]

    async def test_and_it_stays_once_the_emails_are_shown(self, world: _World) -> None:
        on_email, on_task = await self.stored_by_an_earlier_version(world)
        await world.sync()
        world.trash.settle()

        world.org.denied = set()
        for sync in (world.sync, world.full_sync, world.sync):
            await sync()
            assert world.there(on_email, on_task) == [True] * 2
        assert on_email not in world.sent_for_indexing()

    async def test_each_reason_is_told(self, world: _World) -> None:
        """No emails, and a deal that is out of sight."""
        await self.stored_by_an_earlier_version(world)
        world.org.unseen = {DEAL}
        sent = world.notices()

        await world.sync()

        assert (_told(sent, NO_EMAILS), _told(sent, FILES_UNCHECKED)) == (1, 1)

    async def test_a_full_sync_leaves_them_out_with_their_record(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()

        world.org.unseen = {DEAL}
        world.org.queries.clear()
        await world.full_sync()

        assert world.there(DEAL, item, world.item) == [False] * 3
        assert world.where(DEAL, item, world.item) == [LIVE] * 3
        assert world.org.asked("Opportunity", "Id") == [], "it writes what it sees, and need not ask about the rest"

    async def test_a_record_deleted_a_moment_ago_is_not_out_of_sight(self, world: _World) -> None:
        """The delete log of Salesforce names it some minutes later."""
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        sent = world.notices()

        world.org.log_lags = True
        world.delete(DEAL)
        await world.sync()
        assert world.where(DEAL, item, world.item) == [LIVE, TRASH, TRASH]
        assert sent == []

        world.org.log_lags = False
        await world.sync()
        assert world.where(DEAL) == [TRASH]

    async def test_an_archived_task_keeps_its_files_and_nobody_is_told(self, world: _World) -> None:
        """Salesforce archives old tasks by itself: there is no right to ask the admin for."""
        world.org.names_by_file = False
        item = world.somebody_adds(REPORT, "Task", TASK)
        await world.sync()
        sent = world.notices()

        world.org.rows["Task"][TASK]["IsArchived"] = True
        for _ in range(2):
            await world.sync()
            assert world.where(item, world.task_file) == [LIVE] * 2
        assert sent == []

    @pytest.mark.parametrize(("sobject", "field"), [
        ("ContentDocumentLink", "LinkedEntityId"), ("ContentDocumentLink", "ContentDocumentId"), ("Opportunity", "Id"),
        ("EmailMessage", "ActivityId"),
    ], ids=["the links of the records", "the links of the files", "the records", "the emails"])
    async def test_an_answer_that_stops_half_way_takes_nothing_away(
        self, world: _World, sobject: str, field: str,
    ) -> None:
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        world.somebody_adds(REPORT, "EmailMessage", EMAIL)
        gone, left = world.somebody_adds(MINUTES, "Opportunity", DEAL), (f"{REPORT}-{TASK}", world.item, f"{MINUTES}-{CASE}")
        world.org.attach(MINUTES, "Case", CASE)
        await world.sync()
        world.org.take_off(MINUTES, DEAL)

        await world.cut_sync(sobject, field)
        assert world.where(gone, *left) == [LIVE] * 4

        await world.sync()
        assert world.where(gone, *left) == [TRASH, LIVE, LIVE, LIVE]


class TestPrivateOnItsRecords:
    @pytest.mark.parametrize(("hides", "readers"), [
        ("nothing", {"bo@example.com"}), ("its version", {"bo@example.com"}), ("all of it", set()),
    ])
    async def test_only_its_owner_reads_it(self, world: _World, hides: str, readers: set[str]) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.mark(PRIVATE, REPORT)
        if hides != "nothing":
            world.org.closed.add(REPORT)
        if hides == "all of it":
            world.org.rows["ContentDocument"][REPORT]["answer"] = None

        for sync in (world.sync, world.sync, world.full_sync):
            await sync()
            assert world.access(item) == (set(), readers)
            assert world.trash.where(item) == LIVE

    async def test_and_the_people_it_was_shared_with(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.mark(PRIVATE, REPORT)
        world.share(CY, REPORT)
        await world.sync()
        assert world.access(item) == (set(), {"bo@example.com", "cy@example.com"})

        world.org.take_off(REPORT, CY)
        await world.sync()
        assert world.access(item) == (set(), {"bo@example.com"})

        world.mark(OPEN, REPORT)
        await world.sync()
        assert world.access(item) == THROUGH_THE_DEAL

    async def test_a_share_ends_when_the_file_comes_on_another_record(self, world: _World) -> None:
        """Between the same two syncs. The step that stores the new copy does not write the one that was there."""
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.mark(PRIVATE, REPORT)
        world.share(CY, REPORT)
        await world.sync()
        assert world.access(item) == (set(), {"bo@example.com", "cy@example.com"})

        world.org.take_off(REPORT, CY)
        world.org.attach(REPORT, "Case", CASE)
        for sync in (world.sync, world.sync, world.full_sync, world.sync):
            await sync()
            assert world.access(item) == world.access(f"{REPORT}-{CASE}") == (set(), {"bo@example.com"})

    @pytest.mark.parametrize("listed_last", ["bo@example.com", "the new one"])
    @pytest.mark.parametrize("new", ["robert@example.com", "cy@example.com"], ids=["of nobody here", "of somebody here"])
    async def test_its_owner_gets_another_address(self, world: _World, new: str, listed_last: str) -> None:
        """The earlier address stays linked to that user. Cy's own user keeps the address the two have from then on."""
        item, cys = world.somebody_adds(REPORT, "Opportunity", DEAL), f"{MINUTES}-{DEAL}"
        world.org.upload(MINUTES, "minutes", by=CY)
        world.org.attach(MINUTES, "Opportunity", DEAL)
        for document in (REPORT, MINUTES):
            world.mark(PRIVATE, document)
        await world.sync()
        assert (world.access(item), world.access(cys)) == ((set(), {"bo@example.com"}), (set(), {"cy@example.com"}))

        world.user(BO, "Standard", new)
        links = world.trash.graph.collections["appUsers"]
        last = new if listed_last == "the new one" else listed_last
        links[last] = links.pop(last)
        for sync in (world.sync, world.full_sync, world.sync):
            await sync()
            assert (world.access(item), world.access(cys)) == ((set(), {new}), (set(), {"cy@example.com"}))

    async def test_two_people_change_places(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.mark(PRIVATE, REPORT)
        await world.sync()

        world.user(BO, "Standard", "cy@example.com")
        world.user(CY, "Standard", "bo@example.com")
        world.org.rows["User"][BO]["Email"] = "Cy@Example.com"
        await world.sync()

        assert world.access(item) == (set(), {"cy@example.com"})

    @pytest.mark.parametrize("off", ["switched off", "frozen", "nobody's account"])
    async def test_its_owner_cannot_sign_in(self, world: _World, off: str) -> None:
        """Somebody else with that address can, and does not open it in Salesforce either."""
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.mark(PRIVATE, REPORT)
        world.share(CY, REPORT)
        world.org.add("User", PARTNER, UserType="Standard", Email="bo@example.com", IsActive=True)
        await world.sync()
        assert world.access(item) == (set(), {"bo@example.com", "cy@example.com"})

        if off == "nobody's account":
            world.org.rows["User"][BO]["UserType"] = "Guest"
        else:
            world.cannot_sign_in(BO, off)
        for sync in (world.sync, world.full_sync):
            await sync()
            assert world.access(item) == (set(), {"cy@example.com"})

    @pytest.mark.parametrize("then", ["another person is linked too", "frozen"])
    async def test_its_owner_is_not_shown_to_the_connected_user(self, world: _World, then: str) -> None:
        """Then it is the one person who is linked to them."""
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.mark(PRIVATE, REPORT)
        world.org.unseen = {BO}
        await world.sync()
        assert world.access(item) == (set(), {"bo@example.com"})

        if then == "frozen":
            world.cannot_sign_in(BO, then)
        else:
            world.link(BO, "robert@example.com")
        await world.sync()
        assert world.access(item) == (set(), set())

    async def test_who_their_readers_are_is_asked_once(self, world: _World) -> None:
        """The first of these syncs writes the files, and then looks at the access of each."""
        await world.sync()
        for document in (REPORT, MINUTES):
            world.somebody_adds(document, "Opportunity", DEAL)
            world.mark(PRIVATE, document)
        world.share(CY, MINUTES)
        for _ in range(2):
            world.org.queries.clear()
            await world.sync()
            assert len(world.org.asked("User", "Id")) == 1
        assert world.access(f"{MINUTES}-{DEAL}") == (set(), {"bo@example.com", "cy@example.com"})

    @pytest.mark.parametrize("change", ["attached", "a new version", "a new name"])
    @pytest.mark.parametrize(("by", "owner"), [(ANA, "ana@example.com"), (BO, "bo@example.com")],
                             ids=["the admin's", "somebody else's"])
    async def test_marked_so_while_a_sync_runs(self, world: _World, by: str, owner: str, change: str) -> None:
        """The first answer about it in that sync says that it is open, and a later one that it is not."""
        world.org.upload(REPORT, "report", by=by)
        if change != "attached":
            world.org.attach(REPORT, "Opportunity", DEAL)
        await world.sync()
        if change == "attached":
            world.org.attach(REPORT, "Opportunity", DEAL)
        elif change == "a new version":
            world.org.new_version(REPORT)
        else:
            world.rename(REPORT, "Offer 2027")
        first_asked = "ContentDocumentId" if (by, change) == (ANA, "a new version") else "LinkedEntityId"
        world.org.meanwhile = [(f"FROM ContentDocumentLink WHERE {first_asked} IN", lambda: world.mark(PRIVATE, REPORT))]

        await world.sync()

        assert world.org.meanwhile == []
        assert world.access(f"{REPORT}-{DEAL}") == (set(), {owner})

    async def test_a_stop_after_it_was_closed_does_not_keep_it_so(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await world.sync()
        world.mark(PRIVATE)
        await world.stops_once(monkeypatch, lambda: world.access() == (set(), {"ana@example.com"}))

        world.mark(OPEN)
        await world.sync()

        assert world.access() == THROUGH_THE_DEAL

    async def test_a_stop_after_its_readers_were_taken_out_does_not_keep_it_so(self, world: _World) -> None:
        world.mark(PRIVATE)
        for _ in range(2):
            await world.sync()
        record = await world.trash.processor.get_record_by_external_id(CONNECTOR_ID, world.item)
        record.inherit_permissions = False
        await world.trash.processor.on_updated_record_permissions(record, [])
        assert world.access() == (set(), set())

        await world.sync()

        assert world.access() == (set(), {"ana@example.com"})

    @pytest.mark.parametrize("before", [[], [CY]], ids=["one more", "in place of somebody"])
    async def test_a_stop_after_somebody_got_it_does_not_keep_it_for_them(
        self, world: _World, monkeypatch: pytest.MonkeyPatch, before: list[str],
    ) -> None:
        world.mark(PRIVATE)
        for user_id in before:
            world.share(user_id)
        await world.sync()
        readers = world.access()
        for user_id in before:
            world.org.take_off(PLAN, user_id)
        world.share(BO)
        await world.stops_once(monkeypatch, lambda: world.access() == (set(), {"ana@example.com", "bo@example.com"}))

        world.org.take_off(PLAN, BO)
        for user_id in before:
            world.share(user_id)
        await world.sync()

        assert world.access() == readers

    async def test_somebody_who_lost_all_they_held_gets_it_again(self, world: _World) -> None:
        """The platform takes everything from a person who is linked to another user, and from one who cannot sign in."""
        world.mark(PRIVATE)
        world.share(CY)
        await world.sync()
        processor = world.trash.processor
        [cy] = [link for link in await processor.get_all_app_users(CONNECTOR_ID) if link.email == "cy@example.com"]
        await processor.withdraw_app_user_access(CONNECTOR_ID, [cy], drop_grants=True)
        assert world.access() == (set(), {"ana@example.com"})

        await world.sync()

        assert world.access() == (set(), {"ana@example.com", "cy@example.com"})

    async def test_somebody_else_had_their_address_before(self, world: _World) -> None:
        """The platform refuses them the grant until a listing shows who has the address, so none is tried."""
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.mark(PRIVATE, REPORT)
        world.trash.processor.config_service = InMemoryConfigService()
        for bucket in range(BUCKETS):
            await world.trash.processor.config_service.set_config(
                source_accounts_key(CONNECTOR_ID, bucket), {"reused": {"bo@example.com": PARTNER}})

        await world.sync()
        assert world.access(item) == (set(), set())
        processor = world.trash.processor
        processor.on_updated_record_permissions = AsyncMock(wraps=processor.on_updated_record_permissions)
        await world.sync()
        processor.on_updated_record_permissions.assert_not_awaited()

    async def test_attached_to_one_more_record_it_is_private_there_too(self, world: _World) -> None:
        world.mark(PRIVATE)
        await world.sync()

        world.org.attach(PLAN, "Case", CASE)
        await world.sync()

        assert world.access(f"{PLAN}-{CASE}") == world.access() == (set(), {"ana@example.com"})

    @pytest.mark.parametrize(("by", "owner"), [(ANA, "ana@example.com"), (BO, "bo@example.com")],
                             ids=["the admin's", "somebody else's"])
    async def test_it_goes_out_of_the_filter_and_comes_back(self, world: _World, by: str, owner: str) -> None:
        for document, title, *on in ((REPORT, "report", "Opportunity", DEAL), (MINUTES, "minutes", "Account", ACME)):
            world.org.upload(document, title, by=by)
            world.org.attach(document, *on)
            world.mark(PRIVATE, document)
        on_deal, on_account = f"{REPORT}-{DEAL}", f"{MINUTES}-{ACME}"
        await world.sync()
        assert world.access(on_deal) == world.access(on_account) == (set(), {owner})
        world.only_changed_since_2025()
        await world.full_sync()

        for sync in (world.sync, world.sync, lambda: world.sync_without(FILES)):
            await sync()
            assert world.there(DEAL, on_deal, on_account) == [False] * 3
            assert world.access(on_deal) == world.access(on_account) == (set(), set())

        world.change("Opportunity", DEAL, Name="Bigger deal")
        world.org.version(MINUTES).update(Id="068000000000106AAA", LastModifiedDate=_now(), Checksum="md5-2")
        await world.sync()
        assert world.there(DEAL, on_deal, on_account) == [True] * 3
        assert world.access(on_deal) == world.access(on_account) == (set(), {owner})


class TestWhatItCosts:
    async def test_a_sync_without_changes_reads_and_writes_no_file(self, world: _World) -> None:
        world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.somebody_adds(MINUTES, "Account", ACME)
        await world.sync()
        world.trash.settle()
        world.org.queries.clear()

        await world.sync()

        assert [row["externalRecordId"] for row in world.trash.graph.collections[RECORDS].values()
                if row["externalRecordId"] in world.trash.written] == []
        assert world.trash.events == []
        assert _by_id(world.org) == []
        assert len(world.org.asked("ContentDocumentLink", "LinkedEntityId")) == 1, "the links of all the records"
        assert len(world.org.asked("EmailMessage", "ActivityId")) == 1, "the emails of all the tasks"
        assert world.org.asked("ContentDocumentLink", "ContentDocumentId") == [], "and not by file again"

    async def test_a_full_sync_reads_and_writes_each_file_once(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.org.queries.clear()
        updated: list[str] = []
        update = world.trash.processor.on_record_metadata_update

        async def updates(record: Record) -> None:
            updated.append(record.external_record_id)
            await update(record)

        monkeypatch.setattr(world.trash.processor, "on_record_metadata_update", updates)
        await world.full_sync()

        [question] = _by_id(world.org)
        assert question.endswith(f" IN ('{REPORT}')"), "the others came with the list"
        assert sorted(updated) == sorted([item, world.item, world.task_file, world.case_file])

    async def test_the_readers_of_a_private_file_are_written_once(self, world: _World) -> None:
        """Two of them have one address."""
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.mark(PRIVATE, REPORT)
        world.org.add("User", PARTNER, UserType="Standard", Email="bo@example.com", IsActive=True)
        for user_id in (PARTNER, CY):
            world.share(user_id, REPORT)
        processor, again = world.trash.processor, []
        processor.on_updated_record_permissions = AsyncMock(wraps=processor.on_updated_record_permissions)
        for sync in (world.sync, world.sync, world.full_sync, world.sync):
            await sync()
            assert world.access(item) == (set(), {"bo@example.com", "cy@example.com"})
            again.append(processor.on_updated_record_permissions.await_count)
        assert again == [0, 0, 1, 1], "with the new copy, and by a full sync, which writes them all"

        world.mark(OPEN, REPORT)
        await world.sync()
        assert await world.connector._remembered_private_files() == {}

    @pytest.mark.parametrize(("records", "questions", "calls"), [(500, 1, 1), (501, 2, 1), (2_500, 5, 1), (2_501, 6, 2)])
    async def test_five_hundred_records_a_question_and_five_questions_a_call(
        self, world: _World, records: int, questions: int, calls: int,
    ) -> None:
        await world.sync()
        world.org.calls = 0
        await world.sync()
        before = world.org.calls      # 5 records: a deal, a case, a task and two accounts
        for n in range(records - 5):
            world.account(f"001{n:012d}ABC")
        world.org.queries.clear()
        world.org.calls = 0

        await world.sync()

        assert len(world.org.asked("ContentDocumentLink", "LinkedEntityId")) == questions
        assert world.org.calls - before == calls - 1

    async def test_many_files_are_read_five_hundred_at_once(self, world: _World) -> None:
        await world.sync()
        items = [world.somebody_adds(f"069{n:012d}ABC", "Opportunity", DEAL) for n in range(1_001)]
        world.org.queries.clear()

        await world.sync()

        assert all(world.there(*items))
        assert [q.count("','") + 1 for q in _by_id(world.org)] == [500, 500, 1]

    async def test_a_record_that_is_gone_is_not_asked_about(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.delete(DEAL)
        await world.sync()
        assert world.where(DEAL, world.item, item) == [TRASH] * 3
        world.org.queries.clear()

        await world.sync()

        assert [DEAL in question for question in world.org.asked("ContentDocumentLink", "LinkedEntityId")] == [False]

    async def test_a_file_the_filter_leaves_out_is_looked_at_once(self, world: _World) -> None:
        """A file on an account is filtered by its own dates, so its copy stays missing."""
        item = world.somebody_adds(REPORT, "Account", ACME)
        world.only_changed_since_2025()
        await world.sync()
        assert world.copies(REPORT) == set()
        world.org.queries.clear()

        await world.sync()
        assert _by_id(world.org) == []

        world.org.version(REPORT).update(Id="068000000000106AAA", LastModifiedDate=_now(), Checksum="md5-2")
        await world.sync()
        assert world.access(item) == ({ACME}, set())

    async def test_and_again_once_the_filter_lets_through_more(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Account", ACME)
        world.only_changed_since_2025()
        await world.sync()

        world.config["filters"] = {}
        await world.sync()

        assert world.access(item) == ({ACME}, set())


class TestManyQuestionsInOneCall:
    @staticmethod
    def many(world: _World) -> tuple[str, str]:
        """More records than one question names: a file on one of the first and on one of the last."""
        for n in range(600):
            world.account(f"001{n:012d}ABC")
        last = f"001{599:012d}ABC"
        return world.somebody_adds(REPORT, "Account", last), world.somebody_adds(MINUTES, "Opportunity", DEAL)

    @pytest.mark.parametrize("fails", [set(), {0}, {1}, {0, 1}], ids=["none", "the first", "the second", "both"])
    async def test_one_that_is_not_answered_there_is_asked_by_itself(self, world: _World, fails: set[int]) -> None:
        items = self.many(world)
        world.org.fails = fails

        await world.sync()

        assert world.there(*items) == [True] * 2
        assert len(world.org.asked("ContentDocumentLink", "LinkedEntityId")) == 2 + len(fails)

    @pytest.mark.parametrize("instead", [
        {"httpStatusCode": 500, "body": {"message": "An error"}}, {"httpStatusCode": 200, "body": None},
    ], ids=["an error in another form", "nothing"])
    async def test_whatever_it_says_instead(self, world: _World, instead: dict[str, Any]) -> None:
        items = self.many(world)
        world.org.fails, world.org.instead = {0, 1}, instead

        await world.sync()

        assert world.there(*items) == [True] * 2

    async def test_a_refused_request_is_asked_one_by_one(self, world: _World) -> None:
        items = self.many(world)
        world.org.composite = AsyncMock(return_value=SalesforceResponse(success=False, error="HTTP 400", status_code=400))

        await world.sync()

        assert world.there(*items) == [True] * 2
        world.org.composite.assert_awaited_once()

    async def test_every_page_of_an_answer_is_read(self, world: _World) -> None:
        pages = {"/first": [{"Id": "1"}], "/second": [{"Id": "2"}]}

        async def composite(version: str, data: dict[str, Any]) -> SalesforceResponse:
            return SalesforceResponse(success=True, data={"compositeResponse": [
                {"referenceId": part["referenceId"], "httpStatusCode": 200,
                 "body": {"records": [{"Id": f"0-{n}"}], "done": False, "nextRecordsUrl": url}}
                for n, (part, url) in enumerate(zip(data["compositeRequest"], pages))
            ]})

        async def more(next_url: str) -> SalesforceResponse:
            return SalesforceResponse(success=True, data={"records": pages[next_url], "done": True})

        world.org.composite = composite
        world.org.soql_query_next = more
        read = [row["Id"] async for page in world.connector._soql_queries("59.0", ["SELECT 1", "SELECT 2"]) for row in page]

        assert read == ["0-0", "1", "0-1", "2"]


class TestRecordsPipesHubDoesNotHold:
    async def test_their_files_are_not_stored(self, world: _World) -> None:
        unknown = "006000000000009AAA"
        world.somebody_adds(REPORT, "Opportunity", unknown)
        world.org.upload(MINUTES, "minutes")
        world.org.attach(MINUTES, "Lead", "00Q000000000001AAA")
        world.org.attach(PLAN, "Opportunity", unknown)

        for sync in (world.sync, world.sync, world.full_sync):
            await sync()
            assert world.copies(REPORT) == world.copies(MINUTES) == set()
            assert world.copies(PLAN) == {world.item}

    async def test_nor_those_of_one_the_filter_leaves_out(self, world: _World) -> None:
        world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.only_changed_since_2025()

        for sync in (world.sync, world.sync):
            await sync()
            assert world.trash.where(DEAL) is None
            assert world.copies(REPORT) == world.copies(PLAN) == set()

    async def test_a_file_of_nobody_s_record_is_open_to_nobody(self, world: _World) -> None:
        """One that is on no record at all is stored as before, where nobody reads it."""
        world.org.upload(REPORT, "report")
        await world.sync()

        assert world.copies(REPORT) == {REPORT}
        assert world.placed(REPORT) == (world.files_group, {world.files_group})
        assert world.trash.group_readers(world.files_group) == world.trash.readers(REPORT) == set()


async def test_a_store_that_does_not_answer_takes_nothing_away(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    item = world.somebody_adds(REPORT, "Opportunity", DEAL)
    await world.sync()
    world.org.take_off(REPORT, DEAL)

    async def lost(self: TrashStore, *_: object, raise_on_error: bool = False, **__: object) -> list[dict[str, Any]]:
        if raise_on_error:
            raise GraphQueryError("the store went away")
        return []

    with monkeypatch.context() as m, pytest.raises(GraphQueryError):
        m.setattr(TrashStore, "get_nodes_by_filters", lost)
        await world.connector.run_sync()

    assert world.where(item, world.item) == [LIVE] * 2
    await world.sync()
    assert world.where(item, world.item) == [TRASH, LIVE]


async def test_a_list_that_cannot_be_read_stops_no_other_step(world: _World) -> None:
    """The links of the records cannot be asked for: the file step reads again next time, and says so."""
    world.somebody_adds(REPORT, "Opportunity", DEAL)
    world.org.refused = {"ContentDocumentLink"}
    with pytest.raises(IncompleteSyncError):
        await world.connector.run_sync()
    assert world.where(DEAL, CASE, TASK) == [LIVE] * 3

    world.org.refused = set()
    await world.sync()

    assert world.there(f"{REPORT}-{DEAL}", world.item, world.task_file, world.case_file) == [True] * 4
