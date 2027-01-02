"""The text of a deal or case holds what people say about it now: posts, replies, logged calls and case comments.

None of these moves the deal or case itself when it comes, changes or goes. The steps, the content stream and the entities
processor are real. Salesforce is an in-memory org that lists posts by query for a user with View All Data, and gives
Chatter's feed of one record a request, as long as its hourly limit allows.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import CollectionNames, Connectors, ProgressStatus
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce.connector import FROZEN_USERS_SYNC_POINT_KEY
from app.connectors.sources.salesforce.eligibility import READERS_SOQL
from app.models.entities import AppUser
from app.services.graph_db.common.record_visibility import indexed_copy_fields
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.support.log_capture import logged_line
from tests.support.trash_store import TrashStore
from tests.unit.connectors.sources.test_salesforce_field_security import (
    BO,
    CASE,
    GUS,
    _linked,
    _OrgWithRights,
    _World,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import (
    DEAL,
    OFFER,
    OLD,
    PLAN,
    TASK,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

QUIET_DEAL, QUIET_CASE = "006000000000002AAA", "500000000000002AAA"      # nobody says anything new about these
PICTURE = "069000000000004AAA"
CALL = "00T000000000002AAA"      # a logged call

_INSIDE = re.compile(r", \(SELECT ([\w, ]+) FROM (\w+)\)")      # a select among the fields of another
_BY_ITS_POSTS = re.compile(r"Id IN \(SELECT ParentId FROM (\w+) WHERE ([^()]*)\)")
_IS = re.compile(r"(\w+) ?= ?'(\w+)'")
_SAID = {
    "FeedItem": (
        "Id", "ParentId", "Type", "Title", "Body", "IsRichText", "LinkUrl", "RelatedRecordId", "Visibility", "Status",
        "CreatedDate", "CreatedById", "SystemModstamp",
    ),
    "FeedComment": (
        "Id", "ParentId", "FeedItemId", "CommentBody", "IsRichText", "RelatedRecordId", "Status", "CreatedDate", "CreatedById",
        "SystemModstamp",
    ),
}


def _holds(row: dict[str, Any], condition: str) -> bool:
    field, sign, value = re.fullmatch(r"(\w+) (IN|=|!=) (.+)", condition).groups()
    words = re.findall(r"'((?:[^'\\]|\\.)*)'", value) or [value]
    return (str(row[field]).lower() in [re.sub(r"\\(.)", r"\1", word).lower() for word in words]) == (sign != "!=")


def _refused(status: int, code: str, message: str) -> SalesforceResponse:
    return SalesforceResponse(
        success=False, error=f"HTTP {status}", status_code=status, message=json.dumps([{"errorCode": code, "message": message}]))


class _OrgWithPosts(_OrgWithRights):
    def __init__(self) -> None:
        super().__init__()
        self.chatter = True      # False: switched off for the whole org
        self.sites = True      # for partners or customers: without them no post has a Visibility
        self.lists_posts = True      # the connected user has View All Data
        self.sees_tasks = True
        self.addresses: dict[str, str] = {}      # of users, where it is not made from the id
        self.feed_answer: tuple[int, str] | None = None      # what Chatter says instead of a feed
        self.feeds_asked: list[str] = []
        self.hours = 0      # that have passed in the test
        self.rest_at: str | None = None      # the address of what follows the first row of a list within a row; "": none is given
        self._rest: list[dict[str, Any]] = []
        self._changes = 0

    def later(self) -> str:
        """After every change before, and in time for the next sync."""
        self._changes += 1
        return self.ago(200 - self._changes)

    def ago(self, seconds: int) -> str:
        at = datetime.now(timezone.utc) + timedelta(hours=self.hours, seconds=-seconds)
        return at.strftime("%Y-%m-%dT%H:%M:%S.000+0000")

    # --- what people do there ------------------------------------------------------------------------------------

    def _add_said(self, sobject: str, start: str, at: str, fields: dict[str, Any]) -> str:
        said_id = f"{start}{len(self.rows[sobject]) + 1:012}AAA"
        self.add(sobject, said_id, **{
            "CreatedBy": {"Name": "Ana Ruiz"}, "CreatedDate": at, "LastModifiedDate": at, "SystemModstamp": at, **fields})
        return said_id

    def post(self, record: str, body: str | None = None, *, kind: str = "TextPost", at: str = OLD, **fields: object) -> str:
        return self._add_said("FeedItem", "0D5", at, {
            "ParentId": record, "Type": kind, "Body": body, "IsRichText": False, "Visibility": "AllUsers", "Status": "Published", **fields})

    def reply(self, post: str, body: str, *, at: str = OLD, **fields: object) -> str:
        """Salesforce moves the post with it, and not the record."""
        said = self.rows["FeedItem"][post]
        if at != OLD:
            said.update(LastModifiedDate=at, SystemModstamp=at)
        return self._add_said("FeedComment", "0D7", at, {
            "FeedItemId": post, "ParentId": said["ParentId"], "CommentBody": body, "IsRichText": False, "Status": "Published", **fields})

    def plan(self, case: str, activity: str, subject: str) -> str:
        """A task or an event. Salesforce posts that on it. Chatter shows it with the case, a query for the posts of the case
        does not."""
        self.add("Task" if activity.startswith("00T") else "Event", activity,
                 Subject=subject, Status="Not Started", WhatId=case, What={"Type": "Case"})
        return self.post(activity, kind="CreateRecordEvent")

    def log_a_call(self, record: str, words: str, *answers: str) -> None:
        """A logged call is a task, and its post hangs on that."""
        self.add("Task", CALL, Subject="Call with Bo", Description=words, Status="Completed", TaskSubtype="Call",
                 WhatId=record, What={"Type": "Opportunity" if record.startswith("006") else "Case"})
        post = self.post(CALL, kind="CallLogPost")
        for answer in answers:
            self.reply(post, answer)

    def comment(self, case: str, body: str, *, public: bool = True, at: str = OLD) -> str:
        return self._add_said("CaseComment", "00a", at, {"ParentId": case, "CommentBody": body, "IsPublished": public})

    def edit(self, sobject: str, row_id: str, **fields: object) -> None:
        self.rows[sobject][row_id].update(SystemModstamp=self.later(), **fields)

    def with_what_goes_with(self, record_id: str) -> Iterator[dict[str, Any]]:
        yield from super().with_what_goes_with(record_id)
        yield from (reply for reply in self.rows["FeedComment"].values() if reply["FeedItemId"] == record_id)

    def delete(self, row_id: str) -> None:
        at = self.later()
        for row in self.with_what_goes_with(row_id):
            row.update(IsDeleted=True, SystemModstamp=at)

    # --- the REST calls ------------------------------------------------------------------------------------------

    def _rights(self, sobject: str, where: str) -> list[dict[str, Any]] | None:
        """Users can be asked for by their address too, and several can have one."""
        if sobject != "User" or not re.search(r"\b(Id|Email) IN ", where):
            return super()._rights(sobject, where)
        users = [
            {"Id": user, "UserType": self.user_types.get(user, "Standard"), "IsActive": user in self.held,
             "Email": self.addresses.get(user, f"{user}@example.com")}
            for user in (*self.held, *sorted(self.switched_off))
        ]
        ways = [re.sub(r"^\((.*)\)$", r"\1", way).split(" AND ") for way in where.split(" OR ")]
        return [user for user in users if any(all(_holds(user, one) for one in way) for way in ways)]

    def _matches(self, row: dict[str, Any], where: str) -> bool:
        if "(SELECT AccountId " in where:
            return super()._matches(row, where)
        if found := _BY_ITS_POSTS.search(where):
            said, which = found.groups()
            parents = {r["ParentId"] for r in self.rows[said].values() if not r["IsDeleted"] and self._matches(r, which)}
            return row["Id"] in parents and self._matches(row, where.replace(found.group(), ""))
        if "IsLatest = true" in where and row.get("IsLatest") is False:
            return False
        return all((row.get(field) or "")[:15] == value[:15] for field, value in _IS.findall(where)) and super()._matches(row, where)

    def _query(self, q: str, *, deleted: bool) -> SalesforceResponse:
        selected, _, where = q.partition(" WHERE ")
        inside = _INSIDE.findall(selected)
        sobject = re.search(r" FROM (\w+)", _INSIDE.sub("", selected)).group(1)
        if {sobject, *re.findall(r"\(SELECT \w+ FROM (\w+)", where)} & set(_SAID):
            if not self.chatter:
                self.asked.append(q)
                return _refused(400, "INVALID_TYPE", "sObject type 'FeedItem' is not supported.")
            if not self.lists_posts:
                self.asked.append(q)
                # It quotes the query before it says why.
                return _refused(400, "MALFORMED_QUERY", f"\n{q}\n^\nERROR at Row:1:Column:1\n"
                                "Implementation restriction: FeedItem requires a filter by Id")
            if "Visibility" in selected and not self.sites:
                return _refused(400, "INVALID_FIELD", "No such column 'Visibility' on entity 'FeedItem'.")
        answer = super()._query(_INSIDE.sub("", q), deleted=deleted)
        if not answer.success and "INVALID_TYPE" in answer.message:
            return _refused(400, "INVALID_TYPE", f"sObject type '{sobject}' is not supported.")
        if sobject == "Task" and answer.success and not self.sees_tasks:
            answer.data.update(records=[], totalSize=0)
        if sobject == "Task" and answer.success and not deleted:      # only queryAll returns archived ones
            answer.data["records"] = [
                row for row in answer.data["records"] if not self.rows["Task"].get(row["Id"], {}).get("IsArchived")]
        if self.cut_short and q.startswith(self.cut_short) and answer.data["done"]:
            answer.data.update(records=answer.data["records"][:-1], done=False)
        if sobject == "FeedItem" and answer.success and re.search(r"(?<!\w)Id (IN|=)", where):      # by its own id, never a deleted one
            answer.data["records"] = [row for row in answer.data["records"] if not self.rows[sobject][row["Id"]]["IsDeleted"]]
        for row in answer.data["records"] if answer.success else ():
            for fields, name in inside:
                rows = [{f: child.get(f) for f in fields.split(", ")} for child in self.rows[sobject][row["Id"]].get(name) or ()]
                row[name] = {"totalSize": len(rows), "done": True, "records": rows} if rows else None
                if self.rest_at is not None and len(rows) > 1:
                    self._rest = rows[1:]
                    row[name].update(done=False, records=rows[:1], nextRecordsUrl=self.rest_at or None)
        return answer

    async def soql_query_next(self, next_url: str) -> SalesforceResponse:
        assert next_url == self.rest_at
        return SalesforceResponse(success=True, status_code=200, data={"done": True, "records": self._rest})

    async def sobject_describe(self, api_version: str, sobject: str) -> SalesforceResponse:
        if sobject not in _SAID:
            return await super().sobject_describe(api_version, sobject)
        if not self.chatter or sobject in self.no_object:
            return _refused(404, "NOT_FOUND", "The requested resource does not exist")
        names = [name for name in _SAID[sobject] if self.sites or name != "Visibility"]
        return SalesforceResponse(success=True, status_code=200, data={
            "label": sobject,
            "fields": [{"name": name, "label": name, "permissionable": False, "custom": False,
                        "relationshipName": "CreatedBy" if name == "CreatedById" else None} for name in names],
            "childRelationships": [{"relationshipName": name} for name in ("FeedTrackedChanges", "FeedAttachments")
                                   if sobject == "FeedItem"],
        })

    async def record_feed_elements(self, record_group_id: str, version: str) -> SalesforceResponse:
        self.feeds_asked.append(record_group_id)
        if self.feed_answer is not None or not self.chatter:
            return _refused(*(self.feed_answer or (403, "FORBIDDEN")), "no")
        tasks = {t["Id"]: t for kind in ("Task", "Event") for t in self.rows[kind].values()
                 if t.get("WhatId") == record_group_id and not t["IsDeleted"]}
        posts = [p for p in self.rows["FeedItem"].values() if not p["IsDeleted"] and (
            p["ParentId"] == record_group_id or p["ParentId"] in tasks and p["Type"] in ("CallLogPost", "CreateRecordEvent"))]
        return SalesforceResponse(success=True, data={
            "elements": [self._as_chatter_has_it(p, tasks.get(p["ParentId"])) for p in posts], "nextPageUrl": None})

    def _as_chatter_has_it(self, post: dict[str, Any], task: dict[str, Any] | None) -> dict[str, Any]:
        def body(text: str | None) -> dict[str, Any]:
            return {"text": text, "isRichText": False, "messageSegments": [{"type": "Text", "text": text}]}

        replies = [r for r in self.rows["FeedComment"].values() if r["FeedItemId"] == post["Id"] and not r["IsDeleted"]]
        who = post["CreatedBy"]["Name"]
        capabilities: dict[str, Any] = {"comments": {"page": {"items": [
            {"id": r["Id"], "createdDate": r["CreatedDate"], "user": {"name": r["CreatedBy"]["Name"]}, "body": body(r["CommentBody"])}
            for r in replies]}}}
        header = {"text": who}
        if task is not None and post["Type"] == "CallLogPost":
            capabilities["enhancedLink"] = {"title": task["Subject"], "description": task.get("Description")}
        elif task is not None:
            header = {"text": f"{task['Subject']} — {who} created a task."}
            capabilities["recordSnapshot"] = {"recordView": {"id": task["Id"], "name": task["Subject"]}}
        return {"id": post["Id"], "type": post["Type"], "createdDate": post["CreatedDate"], "body": body(post["Body"]),
                "parent": {"id": post["ParentId"]}, "header": header,
                "actor": {"name": who}, "visibility": post["Visibility"], "capabilities": capabilities}


class _WorldWithPosts(_World):
    kind_of_org = _OrgWithPosts
    org: _OrgWithPosts

    def __init__(self) -> None:
        super().__init__()
        self.org.add("Opportunity", QUIET_DEAL, Name="Quiet deal", StageName="Open", OwnerId=BO)
        self.org.add("Case", QUIET_CASE, CaseNumber="00001028", Subject="Quiet case", Status="New", Owner={}, CreatedBy={})

    async def connect(self, person: str, kind: str, *, account: bool = True) -> None:
        """A Salesforce user of that kind, linked to the connector as the user step links each of them. ``account``: they
        have one in PipesHub too."""
        self.org.held[person], self.org.user_types[person] = ["sales"], kind
        await self.link(person, account=account)

    async def link(self, person: str, *, account: bool = True) -> None:
        email = f"{person}@example.com"
        if account:
            self.trash.add_user(email)
        linked = AppUser(id=f"linked-{person}", app_name=Connectors.SALESFORCE, connector_id=self.trash.connector_id,
                         source_user_id=person, org_id=self.trash.org_id, email=email, full_name=person)
        async with self.trash.provider.transaction() as tx_store:
            await tx_store.batch_upsert_app_users([linked], self.trash.org_id)

    def add_user_with_the_address_of(self, person: str, kind: str) -> str:
        """A second user in Salesforce. The connector links an address once, to the user it read last."""
        other = f"{person[:14]}9AAA"
        self.org.held[other], self.org.user_types[other] = ["sales"], kind
        self.org.addresses[other] = f"{person}@Example.com"
        return other

    async def freeze(self, user: str) -> None:
        """Still active in Salesforce, but they cannot sign in. Every sync's user step notes who that is."""
        await self.connector.user_sync_point.update_sync_point(FROZEN_USERS_SYNC_POINT_KEY, {"userIds": [user]})

    def links_in_its_user_step(self, person: str, kind: str) -> None:
        """One who is new in Salesforce, and has an account in PipesHub: the next sync links them."""
        async def link(*_: object) -> None:
            await self.link(person)

        self.org.held[person], self.org.user_types[person] = ["sales"], kind
        self.connector._sync_user_list.side_effect = link

    def switch_off(self, person: str) -> None:
        """In Salesforce. Their row stays there, and the next sync's user step takes the connector away from them."""
        async def withdraw(*_: object) -> None:
            self.trash.graph.delete_node("appUsers", f"linked-{person}")

        del self.org.held[person]
        self.org.switched_off.add(person)
        self.connector._sync_user_list.side_effect = withdraw

    def close_account(self, person: str) -> None:
        self.trash.graph.collections[CollectionNames.USERS.value][f"user-{person}@example.com"]["isActive"] = False

    async def said(self, external_id: str) -> str:
        """The text that is indexed of the record, with the characters people typed."""
        return json.dumps(json.loads(await self.text(external_id)), ensure_ascii=False)

    def settle(self) -> None:
        """Indexing caught up, so search has a text of every record, and the admins read their notices."""
        self.trash.settle()
        for row in self.trash.graph.collections[CollectionNames.RECORDS.value].values():
            row.update(indexed_copy_fields(ProgressStatus.COMPLETED.value))
        self.connector._notify.reset_mock()

    def problems(self) -> list[str]:
        """What the notices since ``settle`` tell the admins, one line for each."""
        notices = [call.args[0].message for call in self.connector._notify.await_args_list]
        return [line for message in notices for line in message.splitlines() if line.startswith("- ")]

    def point(self, key: str) -> dict[str, Any]:
        return next(point for name, point in self.trash.graph.sync_points.items() if name.endswith(f"/{key}"))

    def names(self, text: str, external_id: str) -> bool:
        """Whether the text points to that stored record."""
        return self.trash.row(external_id)["_key"] in text

    def files_of(self, text: str, said_id: str) -> list[str]:
        """The names of the files that a post or reply has in the text."""
        [group] = [group for group in json.loads(text)["block_groups"] if group.get("source_group_id") == said_id]
        return [file["child_name"] for file in group.get("children_records") or ()]

    def queries_for_what_was_said(self) -> list[str]:
        """Those since ``asked`` was cleared."""
        said = re.compile(r" FROM (FeedItem|FeedComment|CaseComment) |TaskSubtype = 'Call'|^SELECT Id, ContentDocumentId FROM ContentVersion ")
        return [q for q in self.org.asked if said.search(q)]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _WorldWithPosts:
    monkeypatch.setattr(TrashStore, "filter_linked_record_ids", _linked, raising=False)
    return _WorldWithPosts()


class TestWithoutTheHourlyLimit:
    @pytest.mark.parametrize("record", [DEAL, CASE])
    async def test_a_record_nobody_posted_on_costs_no_chatter_request(self, world: _WorldWithPosts, record: str) -> None:
        await world.sync()

        await world.text(record)

        assert world.org.feeds_asked == []

    @pytest.mark.parametrize(("sobject", "start", "fields"), [
        ("Opportunity", "006", {"Name": "Deal", "StageName": "Open"}),
        ("Case", "500", {"CaseNumber": "1", "Subject": "Case", "Status": "New", "Owner": {}}),
    ], ids=["deals", "cases"])
    async def test_a_first_import_of_200_records_needs_a_few_queries_and_no_chatter(
        self, world: _WorldWithPosts, sobject: str, start: str, fields: dict[str, Any],
    ) -> None:
        """The limit is used up before it starts."""
        world.org.feed_answer = (503, "REQUEST_LIMIT_EXCEEDED")
        records = [f"{start}{number:012}AAA" for number in range(100, 300)]
        for record in records:
            world.org.add(sobject, record, **fields)
            world.org.reply(world.org.post(record, f"A word on {record}"), f"An answer on {record}")
        await world.sync()
        world.org.asked.clear()

        for record in records:
            text = await world.said(record)
            assert f"A word on {record}" in text
            assert f"An answer on {record}" in text
            assert text.count("A word on") == 1, "and nothing of another record"

        assert world.org.feeds_asked == []
        assert len(world.queries_for_what_was_said()) <= 10

    async def test_many_records_sent_again_by_hand_are_read_together_too(self, world: _WorldWithPosts) -> None:
        deals = [f"006{number:012}AAA" for number in range(100, 130)]
        for deal in deals:
            world.org.add("Opportunity", deal, Name=f"Deal {deal}", StageName="Open")
            world.org.post(deal, f"A word on {deal}")
        await world.sync()
        for deal in deals:
            await world.text(deal)
        records = [await world.trash.processor.get_record_by_external_id(world.connector.connector_id, deal) for deal in deals]

        await world.connector.reindex_records(records)
        world.org.asked.clear()
        for deal in deals:
            assert f"A word on {deal}" in await world.said(deal)

        assert len(world.queries_for_what_was_said()) <= 5

    async def test_every_kind_of_post_says_what_it_said_before(self, world: _WorldWithPosts) -> None:
        """What Chatter's feed shows of each, now without asking Chatter."""
        org = world.org
        org.add_file(OFFER, "offer.pdf", DEAL, "Opportunity")
        org.add_file(PICTURE, "drawing.png", CASE, "Case")
        org.add("ContentVersion", "068000000000099AAA", ContentDocumentId=PICTURE, IsLatest=False)
        fetched = world.connector._fetch_file_as_base64_uri = AsyncMock(return_value="data:image/png;base64,AAAA")
        org.add("Task", CALL, Subject="Call with Bo", Description="He wants < 5 %", Status="Completed", TaskSubtype="Call",
                WhatId=DEAL, What={"Type": "Opportunity"})
        org.post(DEAL, "@Bo Lind please call\nbefore noon, margin < 5 % & more")
        org.post(DEAL, kind="LinkPost", Title="Price list", LinkUrl="https://example.com/prices?a=1&b=2")
        org.post(DEAL, "Which price do we offer?", kind="PollPost")
        org.reply(org.post(DEAL, "The board meets on Monday", kind="QuestionPost", Title="Who decides?"), "Cy does")
        org.post(DEAL, "See the attachment", kind="ContentPost", Title="offer.pdf", RelatedRecordId=f"068{OFFER[3:]}")
        org.post(DEAL, kind="TrackedChange", FeedTrackedChanges=[
            {"FieldName": "Opportunity.StageName", "OldValue": "Open", "NewValue": "Won"},
            {"FieldName": "opportunityCreatedFromLead", "OldValue": None, "NewValue": None}])
        org.post(DEAL, f'<p>As <b>drawn</b></p><p><img src="sfdc://{PICTURE[:15]}" alt="the plan"></img></p>', IsRichText=True)
        org.post(CALL, "Call with Bo", kind="CallLogPost")
        await world.sync()

        text = await world.said(DEAL)

        for words in ("@Bo Lind please call", "before noon, margin < 5 % & more", "Price list", "https://example.com/prices?a=1&b=2",
                      "Which price do we offer?", "Who decides?", "The board meets on Monday", "Cy does", "See the attachment",
                      "Stage: Open → Won", "As **drawn**", "data:image/png;base64,AAAA", "Call with Bo", "He wants < 5 %",
                      "Chatter: Ana Ruiz", "2024-05-01T10:00:00.000Z"):
            assert words in text, words
        assert "FromLead" not in text, "no field, though Salesforce lists it as one"
        assert world.names(text, f"{OFFER}-{DEAL}")
        assert org.feeds_asked == []
        [picture] = [call.args[0] for call in fetched.await_args_list]
        assert picture == f"https://acme.my.salesforce.com/services/data/v59.0/sobjects/ContentVersion/068{PICTURE[3:]}/VersionData"

    async def test_replies_have_their_own_dates_and_come_in_that_order(self, world: _WorldWithPosts) -> None:
        post = world.org.post(DEAL, "Who can come?")
        world.org.reply(post, "Cy can", at="2024-05-04T08:00:00.000+0000")
        world.org.reply(post, "Bo can", at="2024-05-03T08:00:00.000+0000")
        await world.sync()

        text = await world.said(DEAL)

        assert "*2024-05-03T08:00:00.000Z*\\n\\nBo can" in text
        assert text.index("Bo can") < text.index("Cy can")

    async def test_the_files_of_a_post_or_reply_are_named_with_it(self, world: _WorldWithPosts) -> None:
        """Salesforce names an attached file by its version, a picture by its document, and neither with a title."""
        for file, name in ((OFFER, "offer.pdf"), (PICTURE, "drawing.png")):
            world.org.add_file(file, name, DEAL, "Opportunity")
        offer, drawing = (f"068{file[3:]}" for file in (OFFER, PICTURE))
        post = world.org.post(DEAL, "See both", kind="ContentPost", RelatedRecordId=offer, FeedAttachments=[
            {"Type": "Content", "RecordId": offer, "Title": None}, {"Type": "Content", "RecordId": drawing, "Title": None},
            {"Type": "InlineImage", "RecordId": PICTURE, "Title": None}])
        reply = world.org.reply(post, "The first one is old", RelatedRecordId=offer)
        await world.sync()

        text = await world.said(DEAL)

        assert world.files_of(text, post) == ["offer.pdf", "drawing.png"]
        assert world.files_of(text, reply) == ["offer.pdf"]

    @pytest.mark.parametrize(("record", "hidden", "shown"), [
        (DEAL, "Opportunity.Amount", "Opportunity.StageName"), (CASE, "Case.Priority", "Case.Status"),
        (CASE, "Case.ContactId", "Case.Status"),
    ])
    async def test_a_change_says_nothing_of_a_field_that_is_hidden_from_somebody(
        self, world: _WorldWithPosts, record: str, hidden: str, shown: str,
    ) -> None:
        """A query names a field as the describe does, and Chatter by its label."""
        for field in (hidden, shown):
            world.org.post(record, f"{field} before, {field} after", kind="TrackedChange", FeedTrackedChanges=[
                {"FieldName": field, "OldValue": f"{field} before", "NewValue": f"{field} after"}])
        world.org.hide(hidden)
        await world.sync()

        text = await world.said(record)

        assert f"{shown} before → {shown} after" in text
        assert f"{hidden} before" not in text
        assert f"{hidden} after" not in text
        assert world.org.feeds_asked == []

    @pytest.mark.parametrize("status", ["PendingReview", "Draft", "Isolated"])
    async def test_a_post_that_is_not_published_stays_out(self, world: _WorldWithPosts, status: str) -> None:
        """One that waits for approval is seen by its author and the moderators only."""
        world.org.reply(world.org.post(DEAL, "Approved words"), "An unapproved answer", Status=status)
        world.org.post(DEAL, "Unapproved words", Status=status)
        await world.sync()

        text = await world.said(DEAL)

        assert "Approved words" in text
        assert "napproved" not in text

    async def test_an_org_without_sites_is_not_asked_who_sees_a_post(self, world: _WorldWithPosts) -> None:
        """Salesforce refuses the whole query there."""
        world.org.sites = False
        world.org.post(DEAL, "Said without a site")
        await world.sync()

        assert "Said without a site" in await world.said(DEAL)
        assert world.org.feeds_asked == []

    async def test_another_process_reads_the_same_text(self, world: _WorldWithPosts) -> None:
        world.org.post(DEAL, "Said to everybody")
        await world.sync()

        assert "Said to everybody" in await world.text(DEAL, world.another_process())
        assert world.org.feeds_asked == []


def _say(org: _OrgWithPosts, record: str, _post: str, _reply: str) -> None:
    org.post(record, "New words", at=org.later())


def _answer(org: _OrgWithPosts, _record: str, post: str, _reply: str) -> None:
    org.reply(post, "New words", at=org.later())


def _correct_a_post(org: _OrgWithPosts, _record: str, post: str, _reply: str) -> None:
    org.edit("FeedItem", post, Body="New words")


def _correct_a_reply(org: _OrgWithPosts, _record: str, post: str, reply: str) -> None:
    """Salesforce moves the post with it."""
    org.edit("FeedComment", reply, CommentBody="New words")
    org.edit("FeedItem", post)


def _take_back_a_post(org: _OrgWithPosts, _record: str, post: str, _reply: str) -> None:
    org.delete(post)


def _take_back_a_reply(org: _OrgWithPosts, _record: str, _post: str, reply: str) -> None:
    org.delete(reply)


def _take_back_a_reply_that_is_gone_for_good(org: _OrgWithPosts, _record: str, post: str, reply: str) -> None:
    """Not even among the deleted rows: only the post says that something changed."""
    del org.rows["FeedComment"][reply]
    org.edit("FeedItem", post)


# What happens to a post or its reply -> (how, what the text says then, what it no longer says)
POST_CHANGES: dict[str, tuple[Callable[[_OrgWithPosts, str, str, str], None], tuple[str, ...], tuple[str, ...]]] = {
    "a post": (_say, ("New words", "First words", "First answer"), ()),
    "a reply": (_answer, ("New words", "First words", "First answer"), ()),
    "a post edited": (_correct_a_post, ("New words", "First answer"), ("First words",)),
    "a reply edited": (_correct_a_reply, ("New words", "First words"), ("First answer",)),
    "a post deleted": (_take_back_a_post, ("Other words",), ("First words", "First answer")),
    "a reply deleted": (_take_back_a_reply, ("First words",), ("First answer",)),
    "a reply gone for good": (_take_back_a_reply_that_is_gone_for_good, ("First words",), ("First answer",)),
}


class TestADiscussionThatChanges:
    """While nothing about the record itself does."""

    @pytest.mark.parametrize("record", [DEAL, CASE])
    @pytest.mark.parametrize(("change", "says", "no_longer"), POST_CHANGES.values(), ids=POST_CHANGES)
    async def test_it_is_in_the_text_after_the_next_sync_and_only_that_record_is_read_again(
        self, world: _WorldWithPosts, record: str, change: Callable[[_OrgWithPosts, str, str, str], None],
        says: tuple[str, ...], no_longer: tuple[str, ...],
    ) -> None:
        world.org.post(record, "Other words")
        post = world.org.post(record, "First words")
        reply = world.org.reply(post, "First answer")
        for quiet in (QUIET_DEAL, QUIET_CASE):
            world.org.post(quiet, "Said long ago")
        await world.sync()
        text = await world.said(record)
        assert "First words" in text
        assert "First answer" in text
        world.settle()

        change(world.org, record, post, reply)
        await world.sync()

        assert world.trash.written == [record]
        assert world.trash.events == [(world.trash.row(record)["_key"], "updateRecord")]
        text = await world.said(record)
        assert not [words for words in says if words not in text]
        assert not [words for words in no_longer if words in text]
        world.settle()

        await world.sync()
        assert (world.trash.written, world.trash.events) == ([], []), "once"

    @pytest.mark.parametrize("record", [DEAL, CASE])
    async def test_it_brings_in_no_record_the_date_filter_leaves_out(self, world: _WorldWithPosts, record: str) -> None:
        start = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        world.config["filters"] = {"sync": {"values": {
            "created": {"operator": "is_after", "type": "datetime", "value": {"start": start, "end": None}},
        }}}
        await world.sync()
        assert world.trash.row(record) is None

        world.org.post(record, "New words", at=world.org.later())
        await world.sync()

        assert world.trash.row(record) is None

    async def test_the_last_post_taken_back_leaves_a_text_without_any(self, world: _WorldWithPosts) -> None:
        post = world.org.post(DEAL, "First words")
        await world.sync()
        assert "First words" in await world.said(DEAL)

        world.org.delete(post)
        await world.sync()

        text = await world.said(DEAL)
        assert "First words" not in text
        assert "The board wants a discount" in text

    @pytest.fixture
    async def called(self, world: _WorldWithPosts) -> _WorldWithPosts:
        """A deal with a logged call, synced. Salesforce files the post of a call under the task, not under the deal."""
        world.org.add("Task", CALL, Subject="Call with Bo", Description="He is cross", Status="Completed", TaskSubtype="Call",
                      WhatId=DEAL, What={"Type": "Opportunity"})
        world.org.reply(world.org.post(CALL, kind="CallLogPost"), "No wonder")
        await world.sync()
        text = await world.said(DEAL)
        assert not [words for words in ("Call with Bo", "He is cross", "No wonder") if words not in text]
        world.settle()
        return world

    async def test_a_logged_call_that_is_corrected_is_corrected_in_the_deal(self, called: _WorldWithPosts) -> None:
        called.org.edit("Task", CALL, Description="He is happy", LastModifiedDate=called.org.later())

        await called.sync()

        text = await called.said(DEAL)
        assert called.read_again(DEAL)
        assert "He is happy" in text
        assert "He is cross" not in text

    async def test_a_logged_call_that_is_deleted_leaves_the_deal(self, called: _WorldWithPosts) -> None:
        called.org.delete(CALL)

        await called.sync()

        text = await called.said(DEAL)
        assert called.read_again(DEAL)
        assert "He is cross" not in text
        assert "No wonder" not in text

    @pytest.mark.parametrize("view_all_data", [True, False])
    async def test_deals_and_cases_keep_coming_when_the_connected_user_may_read_no_tasks(
        self, called: _WorldWithPosts, *, view_all_data: bool,
    ) -> None:
        """Without the right to activities, with which View All Data goes too."""
        called.org.lists_posts = view_all_data
        called.org.refused, called.org.no_object = {"Task": (400, "INVALID_TYPE")}, {"Task"}
        before = {step: called.point(step)["lastSyncTimestamp"] for step in ("deals", "cases")}
        called.org.edit("Opportunity", DEAL, Amount=70000.0, LastModifiedDate=called.org.later())
        called.org.edit("Case", CASE, Subject="Leaking valve", LastModifiedDate=called.org.later())

        failed = ""
        try:
            await called.connector.run_sync()
        except IncompleteSyncError as e:      # for want of the tasks, which is not the point here
            failed = str(e)

        assert called.stored(DEAL)["amount"] == 70000.0
        assert called.trash.row(CASE)["recordName"] == "Leaking valve"
        assert [step for step, at in before.items() if called.point(step)["lastSyncTimestamp"] <= at] == []
        assert [step for step in ("Opportunity", "Case") if step in failed] == []
        about_tasks = [line for line in called.problems() if "Task" in line or "Activities" in line]
        assert about_tasks, "the admin is told"
        about_posts = [line for line in called.problems() if line not in about_tasks]
        assert ["Give the connected user View All Data" in line for line in about_posts] == ([] if view_all_data else [True])

    async def test_a_reply_to_a_logged_call_is_in_the_deal(self, called: _WorldWithPosts) -> None:
        [post] = called.org.rows["FeedItem"]
        called.org.reply(post, "He called back", at=called.org.later())

        await called.sync()

        assert called.read_again(DEAL)
        assert "He called back" in await called.said(DEAL)

    @pytest.mark.parametrize(("sobject", "record"), [("Opportunity", DEAL), ("Case", CASE)])
    async def test_a_record_that_changed_too_is_read_once(self, world: _WorldWithPosts, sobject: str, record: str) -> None:
        await world.sync()
        world.settle()
        world.org.post(record, "New words", at=world.org.later())
        world.org.edit(sobject, record, LastModifiedDate=world.org.later())
        world.org.asked.clear()

        await world.sync()

        assert world.trash.written == [record]
        assert len([q for q in world.org.asked if f" FROM {sobject} " in q]) == 1
        assert "New words" in await world.said(record)

    async def test_nothing_new_costs_four_queries_however_many_records_there_are(self, world: _WorldWithPosts) -> None:
        for number in range(100, 200):
            deal, case = f"006{number:012}AAA", f"500{number:012}AAA"
            world.org.add("Opportunity", deal, Name=f"Deal {number}", StageName="Open")
            world.org.add("Case", case, CaseNumber=str(number), Subject=f"Case {number}", Status="New", Owner={}, CreatedBy={})
            world.org.post(deal, "Said long ago")
            world.org.comment(case, "Written long ago")
        await world.sync()
        world.settle()
        world.org.asked.clear()

        await world.sync()

        assert (world.trash.written, world.trash.events) == ([], [])
        assert len(world.queries_for_what_was_said()) == 4
        assert len([q for q in world.org.asked if re.search(r" FROM (Opportunity|Case) ", q)]) == 2, "what changed itself"
        assert world.org.feeds_asked == []
        assert world.problems() == []


class TestWhatCannotBeRead:
    """A text is never stored without the posts that belong to it."""

    async def test_a_record_waits_while_chatter_has_reached_its_limit(self, world: _WorldWithPosts) -> None:
        """For a user who may not list posts: there is no other way to them."""
        world.org.lists_posts = False
        world.org.post(DEAL, "First words")
        await world.sync()
        world.org.feed_answer = (503, "REQUEST_LIMIT_EXCEEDED")

        with pytest.raises(HTTPException) as refused:
            await world.text(DEAL)
        assert refused.value.status_code == 429, "the indexer waits, and asks again"

        world.org.feed_answer = None
        assert "First words" in await world.said(DEAL)

    @pytest.mark.parametrize("sobject", ["FeedItem", "FeedComment", "CaseComment"])
    @pytest.mark.parametrize(("status", "code"), [
        (503, "SERVER_UNAVAILABLE"), (500, "UNKNOWN_EXCEPTION"), (403, "REQUEST_LIMIT_EXCEEDED"), (400, "QUERY_TIMEOUT"),
    ])
    async def test_a_list_that_fails_fails_the_text(self, world: _WorldWithPosts, sobject: str, status: int, code: str) -> None:
        world.org.post(CASE, "First words")
        await world.sync()
        world.org.refused = {sobject: (status, code)}

        with pytest.raises(HTTPException):
            await world.text(CASE)
        assert world.org.feeds_asked == [], "it is no answer about what the connected user may list"

        world.org.refused = {}
        assert "First words" in await world.said(CASE)

    @pytest.mark.parametrize("begins", [
        "SELECT Id, ParentId, Type", "SELECT Id, FeedItemId", "SELECT Id, ParentId, IsPublished", "SELECT Id, WhatId, Subject",
    ], ids=["posts", "answers", "case comments", "logged calls"])
    async def test_a_list_that_is_cut_short_fails_the_text(self, world: _WorldWithPosts, begins: str) -> None:
        """Salesforce says that more rows follow, and gives no way to them."""
        world.org.reply(world.org.post(CASE, "First words"), "An answer")
        world.org.comment(CASE, "A comment")
        world.org.log_a_call(CASE, "He is cross")
        await world.sync()
        world.org.cut_short = begins

        with pytest.raises(HTTPException) as cut:
            await world.text(CASE)
        assert cut.value.status_code >= 500, "the indexer asks again"

        world.org.cut_short = None
        assert _says(await world.said(CASE), ("First words", "An answer", "A comment", "He is cross")) == {True}

    async def test_a_list_within_a_post_is_read_to_its_end(self, world: _WorldWithPosts) -> None:
        world.org.post(DEAL, kind="TrackedChange", FeedTrackedChanges=[
            {"FieldName": "Opportunity.StageName", "OldValue": "Offer", "NewValue": "Talks"},
            {"FieldName": "Opportunity.StageName", "OldValue": "Talks", "NewValue": "Signed"}])
        await world.sync()

        world.org.rest_at = ""
        with pytest.raises(HTTPException):
            await world.text(DEAL)

        world.org.rest_at = "/services/data/query/the-rest"
        assert "Signed" in await world.said(DEAL)

    @pytest.mark.parametrize(("status", "code", "waits"), [
        (503, "SERVER_UNAVAILABLE", True), (500, "UNKNOWN_EXCEPTION", True), (403, "REQUEST_LIMIT_EXCEEDED", True),
        (400, "INVALID_TYPE", False), (403, "INSUFFICIENT_ACCESS", False),
    ])
    async def test_nor_is_a_task_without_the_mail_it_stands_for(
        self, world: _WorldWithPosts, status: int, code: str, *, waits: bool,
    ) -> None:
        """An org can have no such mails, or not show them to the connected user. Then the task is all there is."""
        world.org.add("EmailMessage", "02s000000000001AAA", ActivityId=TASK, Subject="Our offer", TextBody="We take 12")
        await world.sync()
        assert _says(await world.said(TASK), ("Our offer", "We take 12", "They want to settle")) == {True}
        world.org.refused = {"EmailMessage": (status, code)}

        if waits:
            with pytest.raises(HTTPException):
                await world.text(TASK)
        else:
            text = await world.said(TASK)
            assert ("They want to settle" in text, "We take 12" in text) == (True, False)

    @pytest.fixture
    async def posted(self, world: _WorldWithPosts) -> _WorldWithPosts:
        world.org.post(DEAL, "First words")
        await world.sync()
        assert "First words" in await world.said(DEAL)
        world.settle()
        return world

    async def test_chatter_that_is_refused_later_leaves_the_last_text(self, posted: _WorldWithPosts) -> None:
        """A feed that is refused says the same as one that never was. Here posts were read before."""
        posted.org.lists_posts = False
        posted.org.feed_answer = (403, "INSUFFICIENT_ACCESS")
        posted.org.edit("Opportunity", DEAL, StageName="Won", LastModifiedDate=posted.org.later())
        await posted.sync()

        with pytest.raises(HTTPException) as refused:
            await posted.text(DEAL)

        assert refused.value.status_code == 403
        assert posted.stored(DEAL)["_key"], "the deal itself is stored as it is now"

    async def test_nor_is_it_taken_for_none_after_a_full_sync(self, posted: _WorldWithPosts) -> None:
        """That clears what was noted about the texts before, and makes them again, maybe in another process."""
        other = posted.another_process()
        assert "First words" in await posted.text(DEAL, other)
        await posted.full_sync()
        assert "First words" in await posted.text(DEAL, other)

        posted.org.lists_posts = False
        posted.org.feed_answer = (403, "INSUFFICIENT_ACCESS")

        with pytest.raises(HTTPException):
            await posted.text(DEAL, other)

    async def test_a_long_query_that_is_refused_is_not_taken_for_an_org_without_posts(self, world: _WorldWithPosts) -> None:
        """Salesforce says the same when it does not know a name in it. So it is asked for one post, and then Chatter."""
        ask = world.org._query

        def refuse_attachments(q: str, *, deleted: bool) -> SalesforceResponse:
            if "FeedAttachments" in q:
                return _refused(400, "INVALID_TYPE", "Didn't understand relationship 'FeedAttachments' in field path.")
            return ask(q, deleted=deleted)

        world.org._query = refuse_attachments
        world.org.post(DEAL, "First words")
        await world.sync()

        assert "First words" in await world.said(DEAL)
        assert world.org.feeds_asked == [DEAL]

    async def test_nor_is_a_describe_that_is_not_there(self, world: _WorldWithPosts) -> None:
        world.org.no_object = {"FeedItem"}
        world.org.post(DEAL, "First words")
        await world.sync()

        assert "First words" in await world.said(DEAL)
        assert world.org.feeds_asked == [DEAL]


class TestAnOrgWithoutChatter:
    """Salesforce refuses every query that names a post, also inside another one."""

    @pytest.fixture
    def without(self, world: _WorldWithPosts) -> _WorldWithPosts:
        world.org.chatter = False
        return world

    async def test_everything_else_comes_in_and_keeps_coming(self, without: _WorldWithPosts) -> None:
        await without.sync()
        assert without.problems() == [], "nothing is wrong"
        for record, words in ((DEAL, "The board wants a discount"), (CASE, "Serial number 4711")):
            assert words in await without.said(record)
        without.settle()

        await _change_everything(without)

        assert without.problems() == []

    @pytest.mark.parametrize(("status", "code"), [(403, "FEATURE_NOT_ENABLED"), (403, "INSUFFICIENT_ACCESS"), (404, "NOT_FOUND")])
    async def test_a_feed_nobody_ever_read_is_no_discussion(self, world: _WorldWithPosts, status: int, code: str) -> None:
        """For a connected user who may not list posts, so that only Chatter can tell."""
        world.org.lists_posts = False
        world.org.feed_answer = (status, code)
        await world.sync()

        assert "The board wants a discount" in await world.said(DEAL)


async def _change_everything(world: _WorldWithPosts) -> None:
    """A deal, a case, a task and a file change. The sync brings all four, and the next one goes on from there."""
    org, steps = world.org, ("deals", "cases", "tasks", "files")
    before = {step: world.point(step)["lastSyncTimestamp"] for step in steps}
    org.edit("Opportunity", DEAL, Amount=70000.0, LastModifiedDate=org.later())
    org.edit("Case", CASE, Subject="Leaking valve", LastModifiedDate=org.later())
    org.edit("Task", TASK, Subject="Call about the contract", LastModifiedDate=org.later())
    org.add_file(OFFER, "offer.pdf", DEAL, "Opportunity")
    org.rows["ContentVersion"][f"068{OFFER[3:]}"].update(SystemModstamp=org.later())

    await world.sync()

    assert world.stored(DEAL)["amount"] == 70000.0
    assert world.trash.row(CASE)["recordName"] == "Leaking valve"
    assert world.trash.row(TASK)["recordName"] == "Call about the contract"
    assert world.trash.row(f"{OFFER}-{DEAL}")["recordName"] == "offer.pdf"
    assert [step for step in steps if world.point(step)["lastSyncTimestamp"] <= before[step]] == []


class TestAUserWhoMayNotListPosts:
    """Without View All Data, whatever else the connected user may read."""

    @pytest.fixture
    def limited(self, world: _WorldWithPosts) -> _WorldWithPosts:
        world.org.lists_posts = False
        world.org.post(DEAL, "First words")
        world.org.comment(CASE, "Written on the case")
        return world

    async def test_every_later_sync_reads_deals_cases_tasks_and_files(self, limited: _WorldWithPosts) -> None:
        await limited.sync()
        limited.settle()

        await _change_everything(limited)

        [problem] = limited.problems()
        assert "View All Data" in problem

    async def test_the_text_still_has_the_posts(self, limited: _WorldWithPosts) -> None:
        """One Chatter request for each record, as before."""
        await limited.sync()

        assert "First words" in await limited.said(DEAL)
        assert limited.org.feeds_asked == [DEAL]

    @pytest.mark.parametrize("activity", ["00T000000000005AAA", "00U000000000005AAA"], ids=["task", "event"])
    async def test_that_somebody_made_a_task_is_not_in_the_text(self, limited: _WorldWithPosts, activity: str) -> None:
        """Chatter says its subject with the case. Who may open the case may not open each task on it."""
        limited.org.post(CASE, "First words")
        limited.org.reply(limited.org.plan(CASE, activity, "Ask about the lawsuit"), "He says no")
        await limited.sync()

        text = await limited.said(CASE)

        assert limited.org.feeds_asked == [CASE]
        assert _says(text, ("First words", "Written on the case")) == {True}
        assert _says(text, ("lawsuit", "He says no")) == {False}
        assert text.count('"comment_thread"') == 2, "nor an empty post"

    async def test_a_logged_call_is(self, limited: _WorldWithPosts) -> None:
        """What people say in a call is its post."""
        limited.org.add("Task", CALL, Subject="Call with Bo", Description="He is cross", Status="Completed", TaskSubtype="Call",
                        WhatId=CASE, What={"Type": "Case"})
        limited.org.reply(limited.org.post(CALL, kind="CallLogPost"), "No wonder")
        await limited.sync()

        assert _says(await limited.said(CASE), ("Call with Bo", "He is cross", "No wonder")) == {True}
        assert limited.org.feeds_asked == [CASE]

    async def test_salesforce_is_not_asked_for_the_list_again_for_every_record(self, limited: _WorldWithPosts) -> None:
        """Nor for the texts asked for later, which the first reading did not bring along."""
        await limited.sync()
        limited.org.asked.clear()

        for record in (DEAL, QUIET_DEAL, CASE, QUIET_CASE) * 2:
            await limited.text(record)

        assert len([q for q in limited.org.asked if " FROM FeedItem " in q]) == 1

    async def test_the_log_says_once_why(self, limited: _WorldWithPosts, caplog: pytest.LogCaptureFixture) -> None:
        await limited.sync()

        with caplog.at_level(logging.INFO, limited.connector.logger.name):
            for record in (DEAL, CASE):
                await limited.text(record)

        logged_line(caplog.records, logging.INFO, "salesforce.posts.not_listed", "MALFORMED_QUERY")

    async def test_the_list_is_tried_again_with_the_next_sync(self, limited: _WorldWithPosts) -> None:
        """The user was given the right, as the notice asks."""
        await limited.sync()
        await limited.text(DEAL)
        assert limited.org.feeds_asked == [DEAL]

        limited.org.lists_posts = True
        limited.org.post(DEAL, "New words", at=limited.org.later())
        await limited.sync()

        assert "New words" in await limited.said(DEAL)
        assert limited.org.feeds_asked == [DEAL], "and not once more"

    async def test_case_comments_need_no_such_right(self, limited: _WorldWithPosts) -> None:
        await limited.sync()

        assert "Written on the case" in await limited.said(CASE)


# What happens to a comment of a case -> (how, what the text says then, what it no longer says)
COMMENT_CHANGES: dict[str, tuple[Callable[[_OrgWithPosts, str], object], tuple[str, ...], tuple[str, ...]]] = {
    "added": (lambda org, _: org.comment(CASE, "New words", at=org.later()), ("First words", "New words"), ()),
    "edited": (lambda org, first: org.edit("CaseComment", first, CommentBody="New words"), ("New words",), ("First words",)),
    "deleted": (lambda org, first: org.delete(first), (), ("First words",)),
}


class TestCaseComments:
    async def test_a_comment_is_in_the_text_with_its_author_and_date(self, world: _WorldWithPosts) -> None:
        world.org.comment(CASE, "The pump is on its way\nby truck")
        world.org.comment(QUIET_CASE, "Of another case")
        await world.sync()

        text = await world.said(CASE)

        for words in ("The pump is on its way", "by truck", "Case comment: Ana Ruiz", "2024-05-01T10:00:00.000Z"):
            assert words in text, words
        assert "Of another case" not in text

    async def test_its_empty_post_in_chatter_is_not_said_beside_it(self, world: _WorldWithPosts) -> None:
        """Salesforce writes one for each comment, with no words."""
        world.org.comment(CASE, "The pump is on its way")
        world.org.post(CASE, kind="CaseCommentPost")
        await world.sync()

        text = await world.said(CASE)

        assert "Chatter: Ana Ruiz" not in text
        assert text.count("The pump is on its way") == 1

    @pytest.mark.parametrize(("change", "says", "no_longer"), COMMENT_CHANGES.values(), ids=COMMENT_CHANGES)
    async def test_what_changes_is_in_the_text_after_the_next_sync(
        self, world: _WorldWithPosts, change: Callable[[_OrgWithPosts, str], object], says: tuple[str, ...], no_longer: tuple[str, ...],
    ) -> None:
        first = world.org.comment(CASE, "First words")
        await world.sync()
        assert "First words" in await world.said(CASE)
        world.settle()

        change(world.org, first)
        await world.sync()

        assert world.trash.written == [CASE]
        text = await world.said(CASE)
        assert not [words for words in says if words not in text]
        assert not [words for words in no_longer if words in text]

    async def test_an_org_without_case_comments_syncs_as_before(self, world: _WorldWithPosts) -> None:
        world.org.refused = {"CaseComment": (400, "INVALID_TYPE")}
        world.org.post(CASE, "First words")
        await world.sync()
        assert "First words" in await world.said(CASE)
        world.settle()

        await _change_everything(world)

        assert world.problems() == [], "nor is Chatter gone"


# What was said about a deal and a case: for everybody, and for internal users only. Comments are on the case.
FOR_ALL = {DEAL: ("The price is 12", "Fine with us"), CASE: ("The price is 12", "Fine with us", "It is on its way")}
INTERNAL = {DEAL: ("Our lowest price is 9", "It is 8 for him"), CASE: ("Our lowest price is 9", "It is 8 for him", "He never pays")}


def _speak_internally_too(org: _OrgWithPosts) -> None:
    """Each post is answered. An answer has no Visibility of its own."""
    for record in (DEAL, CASE):
        org.reply(org.post(record, "The price is 12"), "Fine with us")
        org.reply(org.post(record, "Our lowest price is 9", Visibility="InternalUsers"), "It is 8 for him")
    org.comment(CASE, "It is on its way")
    org.comment(CASE, "He never pays", public=False)


def _says(text: str, words: tuple[str, ...]) -> set[bool]:
    return {word in text for word in words}


class TestWhatIsForInternalUsersOnly:
    """Salesforce does not show it to partners and customers. One text serves all readers of a record."""

    @pytest.fixture
    def spoken(self, world: _WorldWithPosts) -> _WorldWithPosts:
        _speak_internally_too(world.org)
        return world

    @pytest.mark.parametrize("record", [DEAL, CASE])
    @pytest.mark.parametrize("lists_posts", [True, False], ids=["by query", "by Chatter"])
    @pytest.mark.parametrize("kind", ["PowerPartner", "PowerCustomerSuccess", "CustomerSuccess", "CspLitePortal"])
    async def test_it_is_in_no_text_while_one_of_them_has_an_account(
        self, spoken: _WorldWithPosts, kind: str, record: str, *, lists_posts: bool,
    ) -> None:
        spoken.org.lists_posts = lists_posts
        await spoken.connect(GUS, kind)
        await spoken.sync()

        text = await spoken.said(record)

        assert _says(text, INTERNAL[record]) == {False}
        assert _says(text, FOR_ALL[record]) == {True}
        assert len([line for line in spoken.problems() if "partner or customer users have a PipesHub account" in line]) == 1

    @pytest.mark.parametrize(("kind", "account"), [("Standard", True), ("PowerPartner", False), ("CspLitePortal", False)])
    async def test_it_is_in_the_text_while_only_employees_have_one(self, spoken: _WorldWithPosts, kind: str, *, account: bool) -> None:
        """Every user of the Salesforce org is linked, its partners and customers too. Without an account they read nothing."""
        await spoken.connect(BO, "Standard")
        await spoken.connect(GUS, kind, account=account)
        await spoken.sync()

        for record in (DEAL, CASE):
            assert _says(await spoken.said(record), (*INTERNAL[record], *FOR_ALL[record])) == {True}
        assert spoken.problems() == []

    @pytest.mark.parametrize(("kind", "fields"), [
        ("LinkPost", {"Title": "secret list", "LinkUrl": "https://example.com/secret"}),
        ("ContentPost", {"Title": "secret.pdf", "RelatedRecordId": f"068{OFFER[3:]}"}),
        ("QuestionPost", {"Title": "secret question", "Body": "secret words"}),
        ("ActivityEvent", {"Title": "secret visit", "Body": "secret description"}),
        ("CreateRecordEvent", {"Body": "secret description"}),
        ("EmailMessageEvent", {"Body": "secret mail"}),
        ("CaseCommentPost", {"Body": "secret comment"}),
        ("TrackedChange", {"FeedTrackedChanges": [{"FieldName": "Opportunity.StageName", "OldValue": "secret", "NewValue": "Won"}]}),
    ])
    async def test_so_is_every_kind_of_post_with_all_it_names(self, world: _WorldWithPosts, kind: str, fields: dict[str, Any]) -> None:
        """The file of such a post is on the deal too, for internal users only."""
        org = world.org
        for file, name, visibility in ((OFFER, "secret.pdf", "InternalUsers"), (PLAN, "plan.pdf", "AllUsers")):
            org.add_file(file, name, DEAL, "Opportunity")
            org.rows["ContentDocumentLink"][f"{file}-{DEAL}"]["Visibility"] = visibility
        org.reply(org.post(DEAL, kind=kind, Visibility="InternalUsers", **fields), "secret answer")
        org.reply(org.post(DEAL, "See the plan", kind="ContentPost", RelatedRecordId=f"068{PLAN[3:]}"), "Well drawn")
        await world.connect(GUS, "PowerPartner")
        await world.sync()

        text = await world.said(DEAL)

        assert "secret" not in text
        assert not world.names(text, f"{OFFER}-{DEAL}")
        assert _says(text, ("See the plan", "Well drawn", "plan.pdf")) == {True}
        assert world.names(text, f"{PLAN}-{DEAL}")

    @pytest.mark.parametrize("record", [DEAL, CASE])
    async def test_of_the_files_on_a_record_those_for_everybody_stay_in_its_list(self, world: _WorldWithPosts, record: str) -> None:
        """No post names one."""
        for file, name, visibility in ((OFFER, "secret.pdf", "InternalUsers"), (PICTURE, "drawing.pdf", "AllUsers")):
            world.org.add_file(file, name, record, "Opportunity" if record == DEAL else "Case")
            world.org.rows["ContentDocumentLink"][f"{file}-{record}"]["Visibility"] = visibility
        await world.connect(GUS, "PowerPartner")
        await world.sync()

        text = await world.said(record)

        assert (world.names(text, f"{PICTURE}-{record}"), world.names(text, f"{OFFER}-{record}")) == (True, False)

    async def test_a_post_for_everybody_does_not_name_a_file_that_is_not(self, world: _WorldWithPosts) -> None:
        """Salesforce names a file of a post by its version. Who may open it, the file's link to the record says."""
        for file, name, visibility in ((OFFER, "secret.pdf", "InternalUsers"), (PLAN, "plan.pdf", "AllUsers")):
            world.org.add_file(file, name, DEAL, "Opportunity")
            world.org.rows["ContentDocumentLink"][f"{file}-{DEAL}"]["Visibility"] = visibility
        post = world.org.post(DEAL, "See both", kind="ContentPost", FeedAttachments=[
            {"Type": "Content", "RecordId": f"068{file[3:]}", "Title": None} for file in (OFFER, PLAN)])
        reply = world.org.reply(post, "Well drawn", RelatedRecordId=f"068{PLAN[3:]}")
        await world.sync()
        world.org.asked.clear()
        assert world.files_of(await world.said(DEAL), post) == ["secret.pdf", "plan.pdf"]
        assert len([query for query in world.org.asked if " FROM ContentDocumentLink " in query]) == 1, "the files of the deal"

        await world.connect(GUS, "PowerPartner")
        await world.sync()
        world.org.asked.clear()
        text = await world.said(DEAL)

        assert (world.files_of(text, post), world.files_of(text, reply)) == (["plan.pdf"], ["plan.pdf"])
        assert len([query for query in world.org.asked if " FROM ContentDocumentLink " in query]) == 2, "and once for all posts"

    @pytest.mark.parametrize("lists_posts", [True, False], ids=["by query", "by Chatter"])
    async def test_what_people_answer_to_a_case_comment_goes_as_the_comment_does(
        self, world: _WorldWithPosts, *, lists_posts: bool,
    ) -> None:
        """Salesforce makes a post of each comment, without its words, and marks it as the comment is."""
        world.org.lists_posts = lists_posts
        for words, answer, public in (("He never pays", "He did once", False), ("It is on its way", "Thank you", True)):
            world.org.comment(CASE, words, public=public)
            post = world.org.post(CASE, kind="CaseCommentPost", Visibility="AllUsers" if public else "InternalUsers")
            world.org.reply(post, answer)
        await world.connect(GUS, "CspLitePortal")
        await world.sync()

        text = await world.said(CASE)

        assert _says(text, ("It is on its way", "Thank you")) == {True}
        assert _says(text, ("He never pays", "He did once")) == {False}

    async def test_a_logged_call_goes_as_its_post_does(self, world: _WorldWithPosts) -> None:
        """Its words are those of the task."""
        for call, words, visibility in ((CALL, "He is cross", "InternalUsers"), (f"{CALL[:14]}3AAA", "He is happy", "AllUsers")):
            world.org.add("Task", call, Subject="Call with Bo", Description=words, Status="Completed", TaskSubtype="Call",
                          WhatId=DEAL, What={"Type": "Opportunity"})
            world.org.reply(world.org.post(call, kind="CallLogPost", Visibility=visibility), f"{words}, no wonder")
        await world.connect(GUS, "PowerPartner")
        await world.sync()

        text = await world.said(DEAL)

        assert "He is cross" not in text
        assert _says(text, ("He is happy", "He is happy, no wonder")) == {True}

    @pytest.mark.parametrize("record", [DEAL, CASE])
    async def test_a_post_that_is_made_internal_goes_and_one_that_is_opened_comes(self, world: _WorldWithPosts, record: str) -> None:
        """Nothing about the record itself changes."""
        await world.connect(GUS, "PowerPartner")
        opened = world.org.post(record, "Once internal", Visibility="InternalUsers")
        closed = world.org.post(record, "Once for all")
        world.org.reply(opened, "Answered internally")
        world.org.reply(closed, "Answered to all")
        await world.sync()
        text = await world.said(record)
        assert _says(text, ("Once for all", "Answered to all")) == {True}
        assert _says(text, ("Once internal", "Answered internally")) == {False}
        world.settle()

        world.org.edit("FeedItem", opened, Visibility="AllUsers")
        world.org.edit("FeedItem", closed, Visibility="InternalUsers")
        await world.sync()

        assert world.trash.written == [record]
        text = await world.said(record)
        assert _says(text, ("Once for all", "Answered to all")) == {False}
        assert _says(text, ("Once internal", "Answered internally")) == {True}

    async def test_so_does_a_comment(self, world: _WorldWithPosts) -> None:
        await world.connect(GUS, "CspLitePortal")
        opened, closed = world.org.comment(CASE, "Once internal", public=False), world.org.comment(CASE, "Once for all")
        await world.sync()
        text = await world.said(CASE)
        assert ("Once for all" in text, "Once internal" in text) == (True, False)
        world.settle()

        world.org.edit("CaseComment", opened, IsPublished=True)
        world.org.edit("CaseComment", closed, IsPublished=False)
        await world.sync()

        assert world.trash.written == [CASE]
        text = await world.said(CASE)
        assert ("Once for all" in text, "Once internal" in text) == (False, True)

    @pytest.mark.parametrize("lists_posts", [True, False], ids=["by query", "by Chatter"])
    async def test_a_post_without_a_visibility_is_for_all(self, world: _WorldWithPosts, *, lists_posts: bool) -> None:
        """An org without sites for partners or customers has none. Here nobody can say who its people are either."""
        world.org.sites, world.org.lists_posts = False, lists_posts
        await world.connect(BO, "Standard")
        world.org.refused = {"User": (403, "INSUFFICIENT_ACCESS")}
        world.org.reply(world.org.post(DEAL, "Said without a site", Visibility=None), "Answered there")
        await world.sync()

        assert _says(await world.said(DEAL), ("Said without a site", "Answered there")) == {True}

    @pytest.mark.parametrize("answer", ["refused", "cut short"])
    async def test_it_stays_out_while_nobody_can_say_who_is_an_outsider(self, spoken: _WorldWithPosts, answer: str) -> None:
        """A list that is cut short cannot say that nobody else has the address of one who is switched off."""
        await spoken.connect(BO, "Standard")
        if answer == "refused":
            spoken.org.refused = {"User": (403, "INSUFFICIENT_ACCESS")}
        else:
            spoken.switch_off(BO)
            spoken.connector._sync_user_list.side_effect = None
            spoken.org.cut_short = f"{READERS_SOQL} AND Email IN"
        await spoken.sync()

        for record in (DEAL, CASE):
            text = await spoken.said(record)
            assert _says(text, INTERNAL[record]) == {False}
            assert _says(text, FOR_ALL[record]) == {True}

    async def test_it_stays_out_while_salesforce_does_not_show_somebody_who_has_an_account(self, spoken: _WorldWithPosts) -> None:
        """The connected user may not see every partner. Everybody else is known to be an employee."""
        await spoken.connect(BO, "Standard")
        await spoken.connect(GUS, "PowerPartner")
        del spoken.org.held[GUS]
        await spoken.sync()

        for record in (DEAL, CASE):
            text = await spoken.said(record)
            assert _says(text, INTERNAL[record]) == {False}
            assert _says(text, FOR_ALL[record]) == {True}

    @pytest.mark.parametrize("linked", ["Standard", "PowerPartner"])
    async def test_an_address_is_an_employees_as_long_as_they_can_sign_in(self, spoken: _WorldWithPosts, linked: str) -> None:
        """Salesforce has a partner user with it too. The connector is linked to the one it read last."""
        await spoken.connect(BO, linked)
        spoken.add_user_with_the_address_of(BO, "PowerPartner" if linked == "Standard" else "Standard")
        await spoken.sync()

        for record in (DEAL, CASE):
            assert _says(await spoken.said(record), (*INTERNAL[record], *FOR_ALL[record])) == {True}

    @pytest.mark.parametrize("other", ["PowerPartner", "Guest", "CsnOnly", None])
    async def test_one_who_opens_nothing_is_no_outsider(self, spoken: _WorldWithPosts, other: str | None) -> None:
        """Their own user is switched off. Another with the address is a partner user who is frozen, the guest user of a site,
        which often has the address of an admin, or has only Chatter."""
        await spoken.connect(BO, "Standard")
        spoken.switch_off(BO)
        spoken.connector._sync_user_list.side_effect = None
        if other:
            second = spoken.add_user_with_the_address_of(BO, other)
            if other == "PowerPartner":
                await spoken.freeze(second)
        await spoken.sync()

        for record in (DEAL, CASE):
            assert _says(await spoken.said(record), (*INTERNAL[record], *FOR_ALL[record])) == {True}

    async def test_it_stays_out_of_the_first_import_that_links_an_outsider(self, spoken: _WorldWithPosts) -> None:
        """Before its user step nobody is linked."""
        spoken.links_in_its_user_step(GUS, "PowerPartner")
        await spoken.sync()

        for record in (DEAL, CASE):
            assert _says(await spoken.said(record), INTERNAL[record]) == {False}

    async def test_deals_and_cases_wait_while_the_store_does_not_say_who_has_an_account(
        self, spoken: _WorldWithPosts, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Nothing is written of them then, and nothing goes: the next sync asks again."""
        async def unread(*_: object, raise_on_error: bool = False) -> list[AppUser]:
            """As the stores answer: nobody, unless the caller wants to know of it."""
            if raise_on_error:
                raise ConnectionError("no store")
            return []

        await spoken.connect(GUS, "PowerPartner", account=False)
        await spoken.sync()
        spoken.settle()
        spoken.org.edit("Case", CASE, Subject="Leaking valve", LastModifiedDate=spoken.org.later())

        with monkeypatch.context() as broken:
            broken.setattr(TrashStore, "get_app_users", unread)
            with pytest.raises(ConnectionError):
                await spoken.connector.run_sync()
        assert spoken.trash.written == []

        await spoken.sync()
        assert spoken.trash.written == [CASE]

    async def test_one_who_is_linked_as_no_user_of_salesforce_is_not_asked_about(self, world: _WorldWithPosts) -> None:
        """What is no id never gets into a query."""
        await world.link("creator_somebody")

        assert not await world.connector._external_people("59.0")
        assert world.org.asked == []

class TestALoggedCallInTheTextOfItsDeal:
    async def test_it_goes_with_its_replies_where_a_reader_has_no_access_to_tasks(self, world: _WorldWithPosts) -> None:
        world.org.add("Task", CALL, Subject="Call with Bo", Description="He is cross", Status="Completed", TaskSubtype="Call",
                      WhatId=DEAL, What={"Type": "Opportunity"})
        world.org.reply(world.org.post(CALL, kind="CallLogPost", CreatedBy={"Name": "Cy Moe"}), "No wonder")
        world.org.post(DEAL, "First words")
        await world.sync()
        said = ("Call with Bo", "He is cross", "No wonder", "Cy Moe")
        assert _says(await world.said(DEAL), said) == {True}

        world.org.sets["support"].activities = False
        await world.sync()

        text = await world.said(DEAL)
        assert "First words" in text
        assert _says(text, said) == {False}, "nor who logged it"

    async def test_it_stays_when_salesforce_archives_it(self, world: _WorldWithPosts) -> None:
        """A year after it. Only a query for everything returns it from then on."""
        world.org.add("Task", CALL, Subject="Call with Bo", Description="He is cross", Status="Completed", TaskSubtype="Call",
                      WhatId=DEAL, What={"Type": "Opportunity"}, IsArchived=True)
        world.org.reply(world.org.post(CALL, kind="CallLogPost"), "No wonder")
        await world.sync()

        assert _says(await world.said(DEAL), ("Call with Bo", "He is cross", "No wonder")) == {True}

    async def test_the_posts_of_its_other_tasks_are_not_asked_for(self, world: _WorldWithPosts) -> None:
        """Chatter does not show them with the deal, and a deal can have thousands."""
        world.org.post(TASK, "On the task")
        world.org.post(DEAL, "First words")
        await world.sync()
        world.org.asked.clear()

        text = await world.said(DEAL)

        assert "First words" in text
        assert "On the task" not in text
        asked = [q for q in world.org.asked if " FROM FeedItem WHERE ParentId IN " in q]
        assert asked
        assert not [q for q in asked if TASK in q]

    async def test_a_new_one_without_a_post_does_not_bring_its_deal(self, world: _WorldWithPosts) -> None:
        """The text says what its post says. A program can write one without."""
        await world.sync()
        world.settle()
        at = world.org.later()
        world.org.add("Task", CALL, Subject="Call with Bo", Status="Completed", TaskSubtype="Call", WhatId=DEAL,
                      What={"Type": "Opportunity"}, CreatedDate=at, LastModifiedDate=at, SystemModstamp=at)

        await world.sync()

        assert world.trash.row(CALL) is not None
        assert DEAL not in world.trash.written


async def test_a_step_that_fails_leaves_the_other_steps_their_own_list(world: _WorldWithPosts) -> None:
    """What changed is listed once for deals and cases. A list that failed for the deals is asked for again."""
    post = world.org.post(CASE, "First words")
    await world.sync()
    world.settle()
    world.org.edit("FeedItem", post, Body="New words")
    world.org.refused = {"Opportunity": (503, "SERVER_UNAVAILABLE")}

    with pytest.raises(IncompleteSyncError, match="Opportunity"):
        await world.connector.run_sync()

    assert world.trash.written == [CASE]
    assert "New words" in await world.said(CASE)


async def test_a_list_that_was_cut_is_listed_again_for_the_next_step(world: _WorldWithPosts) -> None:
    """Salesforce says more rows follow and gives no way to them. The cases may not pass over what the deals' list lacked."""
    post = world.org.post(CASE, "First words")
    await world.sync()
    world.settle()
    since = world.point("cases")["lastSyncTimestamp"]
    world.org.edit("FeedItem", post, Body="New words")
    world.org.cut_short = "SELECT Id, ParentId, CreatedDate, SystemModstamp FROM FeedItem"

    await world.connector.run_sync()
    assert world.trash.written == [], "the one row is the one that is missing"
    assert world.point("cases")["lastSyncTimestamp"] == since, "and is looked for from there on again"

    world.org.cut_short = None
    await world.sync()
    assert world.trash.written == [CASE]
    assert "New words" in await world.said(CASE)
